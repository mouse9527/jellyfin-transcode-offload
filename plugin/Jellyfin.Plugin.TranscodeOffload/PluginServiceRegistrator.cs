using Jellyfin.Plugin.TranscodeOffload.Integration;
using MediaBrowser.Controller;
using MediaBrowser.Controller.Plugins;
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
        // 计划任务（IScheduledTask / ILibraryPostScanTask）由 Jellyfin 反射发现，不在这里注册
    }
}
