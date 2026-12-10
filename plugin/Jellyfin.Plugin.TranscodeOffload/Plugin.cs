using System;
using System.Collections.Generic;
using System.Globalization;
using Jellyfin.Plugin.TranscodeOffload.Configuration;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Common.Plugins;
using MediaBrowser.Model.Plugins;
using MediaBrowser.Model.Serialization;

namespace Jellyfin.Plugin.TranscodeOffload;

/// <summary>
/// 自动离线转码：按规则找出电视 / Chrome 不能直接播放的片子，交给转码服务（接口 v1），
/// 校验成品后在 Jellyfin 里挂成同一条目的版本。
/// </summary>
public class Plugin : BasePlugin<PluginConfiguration>, IHasWebPages
{
    public const string PluginGuid = "e8ecaa6d-c322-471d-a34b-49e9b8092548";

    public Plugin(IApplicationPaths applicationPaths, IXmlSerializer xmlSerializer)
        : base(applicationPaths, xmlSerializer)
    {
        Instance = this;
    }

    public static Plugin? Instance { get; private set; }

    public override string Name => "Transcode Offload";

    public override Guid Id => Guid.Parse(PluginGuid);

    public override string Description => "把不能直接播放的片子交给转码服务离线转码，成品挂成同一条目的版本。";

    public IEnumerable<PluginPageInfo> GetPages()
    {
        var ns = GetType().Namespace;
        return new[]
        {
            new PluginPageInfo
            {
                Name = Name,
                EmbeddedResourcePath = string.Format(CultureInfo.InvariantCulture, "{0}.Configuration.configPage.html", ns),
            },
            new PluginPageInfo
            {
                Name = "TranscodeOffloadQueue",
                DisplayName = "离线转码",
                EmbeddedResourcePath = string.Format(CultureInfo.InvariantCulture, "{0}.Configuration.queuePage.html", ns),
                EnableInMainMenu = true,
                MenuIcon = "video_settings",
            },
        };
    }
}
