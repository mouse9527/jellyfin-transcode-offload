using Jellyfin.Plugin.TranscodeOffload.Integration;
using MediaBrowser.Controller;
using MediaBrowser.Controller.Plugins;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;

namespace Jellyfin.Plugin.TranscodeOffload;

public class PluginServiceRegistrator : IPluginServiceRegistrator
{
    public void RegisterServices(IServiceCollection serviceCollection, IServerApplicationHost applicationHost)
    {
        serviceCollection.AddSingleton<FfprobeRunner>();
        serviceCollection.AddSingleton<VersionLinker>();
        serviceCollection.AddSingleton<OffloadEngine>();
        serviceCollection.AddSingleton<TrackerService>();
        serviceCollection.AddSingleton<IHostedService>(sp => sp.GetRequiredService<TrackerService>());

        // 播放时按客户端能力选版本（M-776）：全局动作过滤器，只拦 POST Items/{id}/PlaybackInfo；
        // 总开关 PreferDirectPlayVersion + 子开关 PreferDirectPlayServerReorder（默认都关），关着时过滤器直接放行。插件的服务和 Jellyfin 的 MVC 在同一个服务集合里（ApplicationHost.Init）。
        serviceCollection.AddSingleton<PlaybackInfoFilter>();
        serviceCollection.Configure<MvcOptions>(o => o.Filters.AddService<PlaybackInfoFilter>());

        // 网页端（M-776）：启动时检测 File Transformation，装了就注册 index.html 改写；开关在回调里每次看
        serviceCollection.AddHostedService<WebScriptRegistrar>();
        // 计划任务（IScheduledTask / ILibraryPostScanTask）由 Jellyfin 反射发现，不在这里注册
    }
}
