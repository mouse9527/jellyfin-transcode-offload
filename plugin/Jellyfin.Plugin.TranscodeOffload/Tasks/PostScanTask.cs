using System;
using System.Threading;
using System.Threading.Tasks;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using MediaBrowser.Controller.Library;

namespace Jellyfin.Plugin.TranscodeOffload.Tasks;

/// <summary>每次扫库后：先挂已经转好的成品（新成品往往是这次扫库才进库），再找新入库的片子。</summary>
public class PostScanTask : ILibraryPostScanTask
{
    private readonly OffloadEngine _engine;

    public PostScanTask(OffloadEngine engine)
    {
        _engine = engine;
    }

    public async Task Run(IProgress<double> progress, CancellationToken cancellationToken)
    {
        await _engine.TrackOnceAsync(cancellationToken).ConfigureAwait(false);
        await _engine.SweepAsync(progress, cancellationToken).ConfigureAwait(false);
    }
}
