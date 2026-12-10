using System;
using System.Collections.Generic;
using System.Threading;
using System.Threading.Tasks;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using MediaBrowser.Model.Tasks;

namespace Jellyfin.Plugin.TranscodeOffload.Tasks;

/// <summary>按规则扫全库，把「必须离线转」的片子交给转码服务。串行执行（和跟踪、对账共用一把锁）。</summary>
public class SweepTask : IScheduledTask
{
    private readonly OffloadEngine _engine;

    public SweepTask(OffloadEngine engine)
    {
        _engine = engine;
    }

    public string Name => "离线转码：扫描并提交";

    public string Key => "TranscodeOffloadSweep";

    public string Description => "按规则找出电视 / Chrome 不能直接播放的片子，提交给转码服务（插件总开关关着时不做任何事）。";

    public string Category => "Transcode Offload";

    public Task ExecuteAsync(IProgress<double> progress, CancellationToken cancellationToken)
        => _engine.SweepAsync(progress, cancellationToken);

    public IEnumerable<TaskTriggerInfo> GetDefaultTriggers()
    {
        yield return new TaskTriggerInfo { Type = TaskTriggerInfoType.IntervalTrigger, IntervalTicks = TimeSpan.FromHours(6).Ticks };
    }
}
