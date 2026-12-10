using System;
using System.Diagnostics;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using MediaBrowser.Controller.MediaEncoding;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>用 Jellyfin 自带的 ffprobe（jellyfin-ffmpeg）读成品。只读，不写任何文件。</summary>
public sealed class FfprobeRunner
{
    private static readonly TimeSpan Timeout = TimeSpan.FromMinutes(10);
    private readonly IMediaEncoder _mediaEncoder;
    private readonly ILogger<FfprobeRunner> _logger;

    public FfprobeRunner(IMediaEncoder mediaEncoder, ILogger<FfprobeRunner> logger)
    {
        _mediaEncoder = mediaEncoder;
        _logger = logger;
    }

    public string ProbePath
    {
        get
        {
            if (!string.IsNullOrWhiteSpace(_mediaEncoder.ProbePath))
            {
                return _mediaEncoder.ProbePath;
            }

            var ffmpeg = string.IsNullOrWhiteSpace(_mediaEncoder.EncoderPath) ? "ffmpeg" : _mediaEncoder.EncoderPath;
            var dir = Path.GetDirectoryName(ffmpeg);
            var name = Path.GetFileName(ffmpeg).Replace("ffmpeg", "ffprobe", StringComparison.OrdinalIgnoreCase);
            return string.IsNullOrEmpty(dir) ? name : Path.Combine(dir, name);
        }
    }

    /// <summary>返回 ffprobe 的 JSON；读不了返回 null。</summary>
    public async Task<string?> ProbeAsync(string path, CancellationToken ct)
    {
        if (!File.Exists(path))
        {
            return null;
        }

        var psi = new ProcessStartInfo(ProbePath)
        {
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
            CreateNoWindow = true,
        };
        foreach (var a in new[] { "-v", "error", "-show_format", "-show_streams", "-of", "json", path })
        {
            psi.ArgumentList.Add(a);
        }

        using var proc = new Process { StartInfo = psi };
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(Timeout);
        try
        {
            proc.Start();
            var stdout = proc.StandardOutput.ReadToEndAsync(timeout.Token);
            var stderr = proc.StandardError.ReadToEndAsync(timeout.Token);
            await proc.WaitForExitAsync(timeout.Token).ConfigureAwait(false);
            var output = await stdout.ConfigureAwait(false);
            var err = await stderr.ConfigureAwait(false);
            if (proc.ExitCode != 0)
            {
                _logger.LogWarning("ffprobe {Path} 退出码 {Code}：{Err}", path, proc.ExitCode, err);
                return null;
            }

            return output;
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            _logger.LogWarning("ffprobe {Path} 超时", path);
            TryKill(proc);
            return null;
        }
        catch (Exception ex) when (ex is System.ComponentModel.Win32Exception || ex is InvalidOperationException)
        {
            _logger.LogWarning(ex, "ffprobe 跑不起来");
            return null;
        }
    }

    private static void TryKill(Process proc)
    {
        try
        {
            if (!proc.HasExited)
            {
                proc.Kill(true);
            }
        }
        catch (InvalidOperationException)
        {
        }
    }
}
