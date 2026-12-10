using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>测试用的媒体信息构造器。</summary>
internal static class Build
{
    public const string MoviePath = "/media/videostation/Movies/流浪地球2 (2023)/流浪地球2 (2023) - 2160p REMUX.mkv";

    public static MediaFacts Uhd(string path = MoviePath, double level = 153, string range = "HDR10", string transfer = "smpte2084",
                                 int? bitRate = 60_000_000, string audio = "eac3", int channels = 6)
        => new()
        {
            Path = path,
            DurationSeconds = 10_380,
            SizeBytes = 80_000_000_000,
            Video = new VideoFacts
            {
                Codec = "hevc", Profile = "Main 10", Level = level, Width = 3840, Height = 1608, BitDepth = 10,
                PixelFormat = "yuv420p10le", ColorTransfer = transfer, VideoRangeType = range, BitRate = bitRate,
            },
            Audio = { new AudioFacts { Codec = audio, Channels = channels, Language = "chi" } },
            Subtitles = { new SubtitleFacts { Codec = "subrip", Language = "chi", IsText = true } },
        };

    public static MediaFacts Hd(string codec = "hevc", double level = 120, string profile = "Main", int bitDepth = 8, string pix = "yuv420p")
        => new()
        {
            Path = "/media/videostation/Movies/Foo (2020)/Foo (2020).mkv",
            DurationSeconds = 6000,
            Video = new VideoFacts
            {
                Codec = codec, Profile = profile, Level = level, Width = 1920, Height = 1080, BitDepth = bitDepth,
                PixelFormat = pix, ColorTransfer = "bt709", VideoRangeType = "SDR", BitRate = 12_000_000,
            },
            Audio = { new AudioFacts { Codec = "aac", Channels = 2 } },
        };

    public static LedgerEntry Entry(int attempt = 1)
    {
        var key = JobLedger.KeyFor(MoviePath, "2160p HEVC HDR10");
        return new LedgerEntry
        {
            Key = key,
            SourcePath = MoviePath,
            Name = "流浪地球2",
            Label = "2160p HEVC HDR10",
            Basename = "流浪地球2 (2023) - 2160p HEVC HDR10",
            ExpectedOutputPath = "/media/videostation/Movies/流浪地球2 (2023)/流浪地球2 (2023) - 2160p HEVC HDR10.mp4",
            JobId = JobLedger.JobIdFor(key, attempt),
            Attempt = attempt,
            State = EntryState.Submitted,
            Target = TargetPlanner.Make(Uhd(), new RuleSet()).Target!,
        };
    }
}
