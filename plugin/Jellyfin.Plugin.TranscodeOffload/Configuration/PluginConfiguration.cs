using MediaBrowser.Model.Plugins;

namespace Jellyfin.Plugin.TranscodeOffload.Configuration;

/// <summary>
/// 插件配置（存在 Jellyfin /config 的 XML 里，NFS 上所有挂载者都能读到，所以<b>不放令牌</b>：
/// 令牌只从环境变量或文件读，由 k8s Secret 注入）。
/// </summary>
public class PluginConfiguration : BasePluginConfiguration
{
    /// <summary>总开关。默认关：装上插件不会自动提交任何任务。</summary>
    public bool Enabled { get; set; }

    public string ServiceUrl { get; set; } = "http://transcode-offload.media.svc:8080";

    public string TokenEnvVar { get; set; } = "TRANSCODE_OFFLOAD_TOKEN";

    public string TokenFile { get; set; } = "/run/secrets/transcode-offload/caller-token";

    /// <summary>挂版本时让成品当主版本（默认播放成品）。Owner 2026-12-10：合并后默认播放成品版本。</summary>
    public bool PreferOutputAsDefault { get; set; } = true;

    /// <summary>
    /// 播放时按客户端能力选版本（M-776）：被点的版本这台设备不能直接播放、同组里有能直放的版本时，把能直放的排到第一
    /// （原片优先于成品）。和 <see cref="Enabled"/> 独立；默认关。
    /// </summary>
    public bool PreferDirectPlayVersion { get; set; }

    /// <summary>每次扫描最多新提交几部（服务端会排队；限一下避免一次塞几百个）。</summary>
    public int MaxSubmitPerRun { get; set; } = 20;

    /// <summary>插件层面最多提交几次（服务端自己还会换手机重试）。</summary>
    public int MaxAttempts { get; set; } = 2;

    /// <summary>成品转好但 Jellyfin 还没索引时，最多每隔多少分钟触发一次媒体库扫描（0 = 不触发，等定时扫库）。</summary>
    public int ScanCooldownMinutes { get; set; } = 60;

    /// <summary>判定口径和成品规格（JSON，只写要改的字段）；空 = 默认。</summary>
    public string RulesJson { get; set; } = string.Empty;
}
