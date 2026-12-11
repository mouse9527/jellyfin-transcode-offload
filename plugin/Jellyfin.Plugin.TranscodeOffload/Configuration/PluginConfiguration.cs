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
    /// 播放时按客户端能力选版本（M-776）的总开关：被点的版本这台设备不能直接播放、同组里有能直放的版本时，改用能直放的
    /// （原片优先于成品）。下面两个子开关分别管电视等原生客户端（服务端重排）和网页（注入脚本），总开关和子开关都开才生效。
    /// 和 <see cref="Enabled"/> 独立；默认都关。
    /// </summary>
    public bool PreferDirectPlayVersion { get; set; }

    /// <summary>
    /// 子开关：服务端重排 <c>POST /Items/{id}/PlaybackInfo</c> 返回的版本顺序。只对不带 <c>MediaSourceId</c> 的客户端
    /// （例如 Android TV）有用；Jellyfin Web 12.4 播放时总带 <c>MediaSourceId</c>，靠它不生效。默认关。
    /// </summary>
    public bool PreferDirectPlayServerReorder { get; set; }

    /// <summary>
    /// 子开关：经 File Transformation 插件往 jellyfin-web 的 <c>index.html</c> 注入脚本，详情页用浏览器自身能力判断后
    /// 改版本下拉框的默认值。没装 File Transformation 时不生效。默认关。
    /// </summary>
    public bool PreferDirectPlayWebScript { get; set; }

    /// <summary>
    /// 网页默认打开「实验性 PGS 和 VobSub 字幕渲染」（M-815）：经 File Transformation 往 jellyfin-web 的 <c>index.html</c>
    /// 注入脚本，浏览器第一次遇到时把 localStorage 的 <c>subtitlerenderpgs</c> 写成 <c>"true"</c>（留标记，用户自己关掉后不改回）。
    /// 和 <see cref="Enabled"/>、<see cref="PreferDirectPlayVersion"/> 都独立。<b>默认开</b>（Owner 2026-12-11：能在服务端默认打开就不用转）。
    /// 没装 File Transformation 时不生效。
    /// </summary>
    public bool DefaultRenderPgsWebScript { get; set; } = true;

    /// <summary>每次扫描最多新提交几部（服务端会排队；限一下避免一次塞几百个）。</summary>
    public int MaxSubmitPerRun { get; set; } = 20;

    /// <summary>插件层面最多提交几次（服务端自己还会换手机重试）。</summary>
    public int MaxAttempts { get; set; } = 2;

    /// <summary>成品转好但 Jellyfin 还没索引时，最多每隔多少分钟触发一次媒体库扫描（0 = 不触发，等定时扫库）。</summary>
    public int ScanCooldownMinutes { get; set; } = 60;

    /// <summary>判定口径和成品规格（JSON，只写要改的字段）；空 = 默认。</summary>
    public string RulesJson { get; set; } = string.Empty;
}
