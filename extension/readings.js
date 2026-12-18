const missing = new Set(['', '—', '未知', '未提供', '未上报', '未汇报', '不可用', '读取中',
    '等待服务', '接口未提供', '硬件未提供', '供电来源待确认', '供电接口未知',
    '充电状态待确认', '等待电池读数']);

export function flowSeries(rows) {
    if (!Array.isArray(rows)) return [];
    const samples = rows.filter(p => Array.isArray(p) && p.length === 2 &&
        p.every(Number.isFinite) && p[0] >= 0 && p[1] >= 0);
    return samples.some(p => p[1] > 0) ? samples : [];
}

export function fmt(value, unit = '') {
    if (value == null || (typeof value === 'number' && !Number.isFinite(value))) return '';
    const result = String(value).trim();
    return missing.has(result) ? '' : result + unit;
}

const presetLabels = {
    system: '系统管理', eco: '极致省电', balanced: '日常均衡', performance: '性能',
    adaptive: '温控性能', boost: '增强性能',
};

export function presetLabel(power, key = power?.mode) {
    return fmt(power?.presets?.[key]?.label) || presetLabels[key] || '';
}

export function powerSummary(power, systemLabel) {
    if (!power?.mode || power.mode === 'system') return fmt(systemLabel);
    return presetLabel(power);
}

export function wifiSummary(network) {
    if (!network?.available) return '';
    if (network.connected) {
        const strength = Number.isFinite(network.signal) ? fmt(network.signal, '%') : '';
        return [fmt(network.ssid) || '已连接', strength].filter(Boolean).join(' · ');
    }
    return network.enabled === true ? '未连接' : network.enabled === false ? '已关闭' : '';
}

export function bluetoothSummary(adapter) {
    if (!adapter?.available) return '';
    if (adapter.enabled !== true) return adapter.enabled === false ? '已关闭' : '';
    const connected = adapter.devices?.filter(device => device.connected).length;
    return connected ? `已开启 · ${connected} 台已连接` : '已开启';
}

export function audioSummary(audio) {
    const output = audio?.sinks?.find(device => device.default);
    if (!output) return '';
    return [output.mute ? '已静音' : fmt(output.volume, '%'), fmt(output.name)]
        .filter(Boolean).join(' · ');
}
