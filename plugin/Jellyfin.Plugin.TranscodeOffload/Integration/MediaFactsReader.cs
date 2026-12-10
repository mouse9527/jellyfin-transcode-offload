using System;
using System.IO;
using System.Linq;
using Jellyfin.Plugin.TranscodeOffload.Core;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Model.Entities;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>从 Jellyfin 库里已有的流信息（扫库时 ffprobe 过）组出判定用的 MediaFacts，不再自己读文件。</summary>
internal static class MediaFactsReader
{
    public static MediaFacts Read(BaseItem item)
    {
        var streams = item.GetMediaStreams();
        var facts = new MediaFacts
        {
            Path = item.Path ?? string.Empty,
            DurationSeconds = item.RunTimeTicks.HasValue ? TimeSpan.FromTicks(item.RunTimeTicks.Value).TotalSeconds : null,
        };
        try
        {
            if (!string.IsNullOrEmpty(item.Path) && File.Exists(item.Path))
            {
                facts.SizeBytes = new FileInfo(item.Path).Length;
            }
        }
        catch (IOException)
        {
        }
        catch (UnauthorizedAccessException)
        {
        }

        var v = streams.FirstOrDefault(s => s.Type == MediaStreamType.Video && !s.IsExternal);
        if (v is not null)
        {
            facts.Video = new VideoFacts
            {
                Codec = v.Codec ?? string.Empty,
                Profile = v.Profile,
                Level = v.Level,
                Width = v.Width ?? 0,
                Height = v.Height ?? 0,
                BitDepth = v.BitDepth,
                PixelFormat = v.PixelFormat,
                ColorTransfer = v.ColorTransfer,
                VideoRangeType = v.VideoRangeType.ToString(),
                DvProfile = v.DvProfile,
                DvBlCompatId = v.DvBlSignalCompatibilityId,
                RpuPresent = v.RpuPresentFlag == 1,
                BitRate = v.BitRate,
            };
        }

        foreach (var a in streams.Where(s => s.Type == MediaStreamType.Audio))
        {
            facts.Audio.Add(new AudioFacts { Codec = a.Codec ?? string.Empty, Channels = a.Channels, Language = a.Language });
        }

        foreach (var s in streams.Where(s => s.Type == MediaStreamType.Subtitle))
        {
            facts.Subtitles.Add(new SubtitleFacts
            {
                Codec = s.Codec ?? string.Empty,
                Language = s.Language,
                IsText = s.IsTextSubtitleStream,
                IsExternal = s.IsExternal,
            });
        }

        return facts;
    }
}
