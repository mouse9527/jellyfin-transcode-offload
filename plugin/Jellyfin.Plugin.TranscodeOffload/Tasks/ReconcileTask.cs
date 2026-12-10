using System;
using System.Collections.Generic;
using System.Threading;
using System.Threading.Tasks;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using MediaBrowser.Model.Tasks;

namespace Jellyfin.Plugin.TranscodeOffload.Tasks;

/// <summary>对账：已完成的条目里，版本链接被扫库 / 整理目录弄丢的，重新挂回去（参照 Pre-Transcode 的 reconcile）。</summary>
public class ReconcileTask : IScheduledTask
{
    private readonly OffloadEngine _engine;

    public ReconcileTask(OffloadEngine engine)
    {
        _engine = engine;
    }

    public string Name => "离线转码：对账版本链接";

    public string Key => "TranscodeOffloadReconcile";

    public string Description => "检查已转好的片子是否还挂在原片条目下，丢了就重新挂。";

    public string Category => "Transcode Offload";

    public async Task ExecuteAsync(IProgress<double> progress, CancellationToken cancellationToken)
    {
        await _engine.ReconcileAsync(cancellationToken).ConfigureAwait(false);
        await _engine.TrackOnceAsync(cancellationToken).ConfigureAwait(false);
        progress.Report(100);
    }

    public IEnumerable<TaskTriggerInfo> GetDefaultTriggers()
    {
        yield return new TaskTriggerInfo { Type = TaskTriggerInfoType.DailyTrigger, TimeOfDayTicks = TimeSpan.FromHours(4).Ticks };
    }
}
