"""Install only the validated hardware backend from the common package."""
import os
import json
import shutil
import re
from pathlib import Path
import subprocess
import sys

DMI = Path('/sys/class/dmi/id')
LOAD = Path('/etc/modules-load.d/oh-my-panasonic.conf')
BACKENDS = {'sv7': ('pou-firmware', '0.8.5'), 'sr3': ('pou-sr3-fan', '0.2.5')}
LEGACY = (('pou-firmware','0.7.1'), ('pou-firmware','0.7.2'), ('pou-firmware','0.8.0'),
          ('pou-firmware','0.8.1'), ('pou-sr3-fan','0.1.0'), ('pou-sr3-fan','0.2.0'),
          ('pou-sr3-fan','0.2.1'), ('pou-sr3-fan','0.2.2'), ('pou-firmware','0.8.2'),
          ('pou-firmware','0.8.3'), ('pou-sr3-fan','0.2.3'),
          ('pou-firmware','0.8.4'), ('pou-sr3-fan','0.2.4'))
SR3_BIOS = frozenset(('V1.00L12', 'V1.00L27'))


def supports_sr3(identity):
    return (identity.get('product_name') == 'CFSR3-1'
            and identity.get('product_sku') == 'CF-SR3SKAKS'
            and identity.get('bios_version') in SR3_BIOS)


def capabilities(identity=None):
    if identity is None:
        identity = {}
        for name in ('product_name', 'product_sku', 'bios_version'):
            try:
                identity[name] = (DMI/name).read_text().strip()
            except OSError:
                identity[name] = ''
    if identity.get('product_name') == 'CFSV7-3L' and identity.get('bios_version') == 'V3.11L22':
        modules = ['pou_firmware']
        if identity.get('product_sku') == 'CF-SV7HD9VS':
            modules.append('pou_battery')
        return dict(model='sv7', modules=modules, battery='pou_battery' in modules,
                    sleep_events=False, maximum_w=None)
    if supports_sr3(identity):
        return dict(model='sr3', modules=['pou_sr3_fan', 'pou_battery'], battery=True,
                    sleep_events=identity['bios_version'] == 'V1.00L27', maximum_w=35)
    return dict(model=None, modules=[], battery=False, sleep_events=False, maximum_w=None)


def selection(identity=None):
    info = capabilities(identity)
    return info['model'], info['modules']


def run(*args):
    return subprocess.run(args, check=True, text=True)


def registered(name, version):
    return bool(subprocess.check_output(['dkms', 'status', '-m', name, '-v', version], text=True).strip())


def unload():
    for module in ('pou_battery', 'pou_firmware', 'pou_sr3_fan'):
        if (Path('/sys/module')/module).exists():
            run('rmmod', module)


def stale_modules(modules, sys_modules=Path('/sys/module')):
    # modprobe succeeds without replacing an early-boot copy that is already loaded.
    for module in modules:
        loaded = sys_modules / module
        if not loaded.is_dir():
            continue
        for field in ('version', 'srcversion'):
            attr = loaded / field
            if not attr.is_file():
                continue
            saved = subprocess.check_output(['modinfo', '-F', field, module], text=True).strip()
            if saved and attr.read_text().strip() != saved:
                return True
    return False


def embedded_images(kernels, boot=Path('/boot')):
    result = []
    for release in kernels:
        if not re.fullmatch(r'[\w.+-]+', release):
            raise ValueError('无效的内核版本')
        image = boot / f'initrd.img-{release}'
        if not image.is_file():
            continue
        tool = shutil.which('lsinitramfs') or shutil.which('lsinitrd')
        if not tool:
            raise RuntimeError('无法检查启动镜像中的驱动')
        contents = subprocess.check_output([tool, str(image)], text=True, errors='replace')
        if re.search(r'/pou_(battery|firmware|sr3_fan)\.ko(?:\.(?:gz|xz|zst))?$', contents, re.M):
            result.append(release)
    return result


def refresh_images(kernels, boot=Path('/boot')):
    for release in kernels:
        if not re.fullmatch(r'[\w.+-]+', release):
            raise ValueError('无效的内核版本')
        image = boot / f'initrd.img-{release}'
        before = image.stat()
        run('nice', '-n', '15', 'update-initramfs', '-u', '-k', release)
        after = image.stat()
        if not after.st_size or (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns):
            raise RuntimeError(f'启动镜像未更新：{release}')


def kernel_targets(running, boot=Path('/boot'), modules=Path('/lib/modules')):
    targets = [running]
    for image in sorted(boot.glob('vmlinuz-*')):
        release = image.name.removeprefix('vmlinuz-')
        if release != running and image.is_file() and (modules/release/'build'/'Makefile').is_file():
            targets.append(release)
    return targets


TX = Path('/var/lib/oh-my-panasonic/driver-upgrade')
SOURCES = Path('/usr/src')


def restore_sources():
    for name, version in (*BACKENDS.values(), *LEGACY):
        dest = SOURCES / f'{name}-{version}'
        backup = TX / dest.name
        if backup.is_dir() and not dest.exists():
            shutil.copytree(backup, dest)


def installed_kernels(name,version):
    if not registered(name,version):
        return []
    rows = subprocess.check_output(['dkms','status','-m',name,'-v',version],text=True)
    result = []
    for row in rows.splitlines():
        match = re.fullmatch(re.escape(f'{name}/{version}')+r', ([\w.+-]+), [\w-]+: installed(?:\s.*)?',row)
        if match:
            result.append(match[1])
    return result


def rollback():
    restore_sources()
    manifest = TX/'switch.json'
    if not manifest.is_file():
        return
    data = json.loads(manifest.read_text())
    name,version = data['candidate']
    if (name,version) not in BACKENDS.values():
        raise ValueError('未知的恢复事务')
    added = set(installed_kernels(name,version)) - set(data['previous_candidate'])
    if os.uname().release in added:
        unload()
    for kernel in data['kernels']:
        if kernel in added:
            run('dkms','uninstall','-m',name,'-v',version,'-k',kernel)
    for old, old_version, kernel in data['old']:
        if kernel not in installed_kernels(old,old_version):
            run('dkms','install','--force','-m',old,'-v',old_version,'-k',kernel)
    if data['autoload'] is None:
        LOAD.unlink(missing_ok=True)
    else:
        LOAD.write_text(data['autoload'])
    for module in data['loaded']:
        run('modprobe',module)
    refresh_images(data.get('refresh', []))
    manifest.unlink()


def finish():
    if not TX.is_dir():
        return
    manifest = TX/'switch.json'
    if manifest.is_file():
        data = json.loads(manifest.read_text())
        images = embedded_images(data['kernels'])
        if images:
            # Keep rollback active until every affected image has been rebuilt.
            from .care import atomic
            data['refresh'] = images
            atomic(manifest, data)
            refresh_images(images)
    # Configuration and service startup have succeeded. Never remove a working
    # candidate as a consequence of a later failure to retire old sources.
    (TX/'switch.json').unlink(missing_ok=True)
    for name,version in LEGACY:
        source = SOURCES/f'{name}-{version}'
        if not (TX/source.name).is_dir() or installed_kernels(name,version):
            continue
        if registered(name,version):
            try:
                run('dkms','remove','-m',name,'-v',version,'--all')
            except subprocess.CalledProcessError as exc:
                print(f'保留旧驱动源码: {exc}', file=sys.stderr)
                continue
        if source.is_dir():
            shutil.rmtree(source)
    shutil.rmtree(TX)


def install():
    restore_sources()
    backend, modules = selection()
    if backend is None:
        # A disk may have moved from a supported laptop to an unknown model.
        remove()
        return
    name, version = BACKENDS[backend]
    if (TX/'switch.json').exists():
        rollback()
    existing = registered(name, version)
    kernels = kernel_targets(os.uname().release)
    try:
        if not existing:
            run('dkms', 'add', '-m', name, '-v', version)
        for kernel in kernels:
            run('nice', '-n', '15', 'dkms', 'build', '-m', name, '-v', version, '-k', kernel, '-j', '1')
    except Exception:
        if not existing and registered(name,version):
            run('dkms','remove','-m',name,'-v',version,'--all')
        raise
    present = installed_kernels(name,version)
    old = [(n,v,k) for n,v in (*LEGACY,*BACKENDS.values()) if (n,v)!=(name,version)
           for k in installed_kernels(n,v) if k in kernels]
    switch = bool(old or any(k not in present for k in kernels) or stale_modules(modules))
    if switch or TX.is_dir():
        TX.mkdir(parents=True,mode=0o700,exist_ok=True)
        data = dict(candidate=(name,version), previous_candidate=present,kernels=kernels,old=old,
                    loaded=[m for m in ('pou_firmware','pou_sr3_fan','pou_battery') if (Path('/sys/module')/m).exists()],
                    autoload=LOAD.read_text() if LOAD.is_file() else None)
        from .care import atomic
        atomic(TX/'switch.json',data)
    if switch:
        unload()
        for n,v,k in old:
            run('dkms','uninstall','-m',n,'-v',v,'-k',k)
        for kernel in kernels:
            if kernel not in present:
                run('dkms', 'install', '-m', name, '-v', version, '-k', kernel)
    for module in modules:
        run('modprobe', module)
    if stale_modules(modules):
        raise RuntimeError('运行中的驱动与已安装版本不一致')
    LOAD.parent.mkdir(parents=True, exist_ok=True)
    LOAD.write_text('\n'.join(modules)+'\n')
    LOAD.chmod(0o644)
    run('systemctl', 'enable', 'pou-firmware-restore.service')
    run('systemctl', 'restart', 'pou-firmware-restore.service')


def remove():
    affected = {k for n, v in (*BACKENDS.values(), *LEGACY) for k in installed_kernels(n, v)}
    images = embedded_images(sorted(affected))
    unload()
    for name, version in (*BACKENDS.values(), *LEGACY):
        if registered(name, version):
            run('dkms', 'remove', '-m', name, '-v', version, '--all')
    LOAD.unlink(missing_ok=True)
    refresh_images(images)
    run('systemctl', 'disable', '--now', 'pou-firmware-restore.service')


if __name__ == '__main__':
    actions = {'install':install,'remove':remove,'rollback':rollback,'finish':finish}
    if os.geteuid() != 0 or len(sys.argv) != 2 or sys.argv[1] not in actions:
        raise SystemExit('Usage (root): python3 -I -m panasonic_on_ubuntu.hardware install|remove')
    actions[sys.argv[1]]()
