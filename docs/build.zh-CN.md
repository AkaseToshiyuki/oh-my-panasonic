# 构建指南

目标系统为 Ubuntu 26.04 amd64 / GNOME 50。构建需要 Python 3.12+、Rust 1.88+ 和 C/C++ 工具链，运行时需要 Python 3.10+。源码不包含模型、上游 Facelock 检出或预编译依赖。

## 主程序与硬件模块

```sh
sudo apt install git gnu-efi build-essential cargo rustc pkg-config libsystemd-dev libtss2-dev dpkg-dev python3-gi python3-gi-cairo python3-evdev gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-nm-1.0
export CARGO_BUILD_JOBS=2
(umask 077; cd vendor/letsnote-wheelpad; cargo test --locked)
git clone https://github.com/tyvsmith/facelock.git ../facelock
python3 tools/build_pose_helper.py ../facelock
PYTHONPATH=src python3 -m unittest discover -s tests -v
python3 tools/check_release.py
python3 tools/build_deb.py
```

Facelock 固定于提交 `352bbbcb0f8f61cc21e36a1f038442e94fa6e26b`，构建器从该提交的干净归档编译。主包构建器自动编译 WheelPad。Cargo 使用锁文件；首次构建需要下载依赖。构建器自动收集实际使用的 Rust 依赖许可证，缺少授权文本时停止，并将编译机的私人路径替换为通用构建路径。

姿态辅助程序会先检查编译器、固定源码提交和 TPM 开发库。缺少 `tss2-sys` 等接口时安装 `libtss2-dev`（版本至少 4.1.3）；已有 TPM 运行库不能代替开发包。Cargo 返回 101 时，请查看前面的下载或编译错误，修复相应问题后再重试。依赖缺失、下载或编译失败会正常退出，不作为应用崩溃上报。

输出位于 `dist/`：

| 文件 | 用途 |
| --- | --- |
| `oh-my-panasonic_0.25.0~rc1_amd64.deb` | 所有机型共用的主程序与硬件模块源码 |
| `panasonic-on-ubuntu_0.25.0~rc1_all.deb` | 保留旧包升级和可选组件依赖的空兼容包 |

主包不包含 Panasonic 专有固件。安装器根据 DMI 型号、SKU 和 BIOS 自动选择模块；SV7 后端内部版本为 0.8.5，SR3 后端为 0.2.5，两者共享电池模块源码。只有匹配的后端注册到 DKMS 并自动加载，内核升级时由 DKMS 重建。安装需匹配当前内核的头文件，Secure Boot 环境还需要模块签名。

主包构建器还使用 GNU-EFI 编译启动守卫并收集其授权声明；安装本包不会自动修改 EFI 启动项。`python3 tools/test_bootguard_vm.py --run` 使用受 CPU 和内存限制的 KVM / OVMF 虚拟机验证启用、健康确认及失败回退，不访问宿主固件变量。

## 可选人脸与核显组件

主程序可在未安装 Facelock 时使用其余功能。要启用人脸功能，需要另外安装与上述固定提交兼容的 Facelock 0.2.0，并根据其文档配置红外摄像头、TPM 和合法获得的模型。不要将个人录入数据纳入软件包。

`tools/build_face_gpu_deb.py --help` 提供共用核显组件的构建入口。UHD 620 使用 Intel legacy OpenCL 驱动，Iris Xe 使用当前 Intel OpenCL 驱动；按已识别的机型及 GPU 自动选择。需要固定 Facelock 提交、OpenVINO 2025.4.0 Linux x86_64 wheel、OpenSSL 开发头文件和对应驱动。构建脚本校验 wheel 的 SHA-256：

`6b581cf1c3fa759495eb051d1ec5be4b5cb61a4e15265db7b9d56260ea5925d0`

GPU 包要求 `facelock (= 0.2.0-1~ubuntu26.04.1)`。它不是主包的必需依赖，也不包含在本次预构建发布物中。使用源码构建入口并确认所有依赖授权后再自行分发；本机模型编译由 `pou-face-gpu-prepare` 完成，不上传模型。

## 验证

Python 单元测试和 WheelPad Rust 测试不操作实际硬件。图形测试需要 GNOME / GTK 环境；协议测试使用隔离总线：

```sh
PYTHONPATH=src dbus-run-session -- python3 tools/check_power_profiles_bus.py
PYTHONPATH=src GSK_RENDERER=cairo GDK_BACKEND=x11 OMP_PRIVATE_BUS_TEST=1 xvfb-run -a dbus-run-session -- python3 tools/gui_bluetooth_flow.py
```

`tools/validate_*.py` 和 `tools/verify_display_preview.py` 等实机工具默认显示帮助，显式传入 `--run` 才执行。运行前保存工作；显示测试会暂时改变屏幕配置，电源测试会实际改变设备设置。

功耗限制的只读检查：

```sh
sudo python3 tools/inspect_power_limits.py --run --output /var/tmp/omp-power-before.json --backup-dir /var/tmp/omp-power-backup
python3 tools/inspect_power_limits.py --verify-backup /var/tmp/omp-power-backup
python3 tools/inspect_power_limits.py --compare /var/tmp/omp-power-before.json /var/tmp/omp-power-after.json
```

前后快照需分别采集，文件和备份目录必须尚不存在。工具读取已有 MSR、sysfs 和 EFI 变量接口，不加载驱动、不调整功耗、不启动负载。接口不可读时保留缺失状态；未知固件不套用其他版本的变量偏移。备份包含私有配置，仅留在本机，不纳入源码或发布物；它不包含完整固件，也不代表已经具备开机失败后的恢复能力。比较结果为 `matched` 只表示采集到的项目一致。工具不会代替电源服务的 85°C 温控保护。

安装后可逐文件比较发布包：

```sh
python3 tools/verify_installed.py dist/oh-my-panasonic_0.25.0~rc1_amd64.deb
```

## 发布

只发布通过检查的 Git 提交及 `dist/` 中本版本的指定包；不要归档整个工作区。用 `git archive` 导出源码，附带 SHA-256 校验文件。检查源码归档和 deb 内不存在日志、研究文件、个人设置、模型或凭据。

当前发布为 CF-SV7 / CF-SR3 的统一版本，可选启动守卫的验证范围见硬件兼容说明。发布到托管平台后应启用私有漏洞报告，并在仓库说明中设置真实的支持入口。
