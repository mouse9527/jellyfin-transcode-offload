using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

public class OutputVerifierTests
{
    private const string Good = """
    {
      "streams": [
        { "index": 0, "codec_name": "hevc", "codec_type": "video", "profile": "Main 10", "level": 153,
          "width": 3840, "height": 1608, "color_transfer": "smpte2084", "disposition": { "attached_pic": 0 } },
        { "index": 1, "codec_name": "aac", "codec_type": "audio", "profile": "LC", "channels": 6 },
        { "index": 2, "codec_name": "mjpeg", "codec_type": "video", "width": 600, "height": 900, "disposition": { "attached_pic": 1 } }
      ],
      "format": { "duration": "10380.512000", "format_name": "mov,mp4,m4a,3gp,3g2,mj2" }
    }
    """;

    private static TargetSpec Target() => TargetPlanner.Make(Build.Uhd(), new RuleSet()).Target!;

    [Fact]
    public void ParsesAndIgnoresCoverArt()
    {
        var p = OutputVerifier.Parse(Good);
        Assert.Equal("hevc", p.Video!.Codec);
        Assert.Equal(3840, p.Video.Width);
        Assert.Equal(153, p.Video.Level);
        Assert.Single(p.Audio);
        Assert.Equal(10380.512, p.DurationSeconds!.Value, 3);
    }

    [Fact]
    public void GoodOutputPasses() => Assert.Empty(OutputVerifier.Verify(OutputVerifier.Parse(Good), Target(), 10_380));

    [Fact]
    public void LevelAboveTargetFails()
    {
        var p = OutputVerifier.Parse(Good.Replace("\"level\": 153", "\"level\": 156", StringComparison.Ordinal));
        Assert.Contains(OutputVerifier.Verify(p, Target(), 10_380), s => s.StartsWith("level", StringComparison.Ordinal));
    }

    [Fact]
    public void LostHdrFails()
    {
        var p = OutputVerifier.Parse(Good.Replace("smpte2084", "bt709", StringComparison.Ordinal));
        Assert.Contains(OutputVerifier.Verify(p, Target(), 10_380), s => s.Contains("HDR10", StringComparison.Ordinal));
    }

    [Fact]
    public void WrongProfileOrCodecFails()
    {
        var p = OutputVerifier.Parse(Good.Replace("Main 10", "Main", StringComparison.Ordinal).Replace("\"aac\"", "\"ac3\"", StringComparison.Ordinal));
        var problems = OutputVerifier.Verify(p, Target(), 10_380);
        Assert.Contains(problems, s => s.StartsWith("profile", StringComparison.Ordinal));
        Assert.Contains(problems, s => s.StartsWith("音频编码", StringComparison.Ordinal));
    }

    [Fact]
    public void TruncatedOutputFails()
    {
        // 容差 max(2s, 0.5% × 原片时长) ≈ 52s
        Assert.Empty(OutputVerifier.Verify(OutputVerifier.Parse(Good), Target(), 10_420));
        Assert.Contains(OutputVerifier.Verify(OutputVerifier.Parse(Good), Target(), 10_500), s => s.StartsWith("时长", StringComparison.Ordinal));
    }

    [Fact]
    public void TooManyChannelsOrNoAudioFails()
    {
        var p = OutputVerifier.Parse(Good.Replace("\"channels\": 6", "\"channels\": 8", StringComparison.Ordinal));
        Assert.Contains(OutputVerifier.Verify(p, Target(), null), s => s.StartsWith("声道", StringComparison.Ordinal));
        p.Audio.Clear();
        Assert.Contains("没有音轨", OutputVerifier.Verify(p, Target(), null));
    }

    [Fact]
    public void OversizeFails()
    {
        var p = OutputVerifier.Parse(Good.Replace("\"width\": 3840", "\"width\": 4096", StringComparison.Ordinal));
        Assert.Contains(OutputVerifier.Verify(p, Target(), null), s => s.StartsWith("分辨率", StringComparison.Ordinal));
    }
}
