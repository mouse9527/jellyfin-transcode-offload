using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

public class RuleEvaluatorTests
{
    private static readonly RuleSet Rules = new();

    [Fact]
    public void UhdHevcLevelAboveLimitIsMust()
    {
        var v = RuleEvaluator.Evaluate(Build.Uhd(level: 156), Rules);
        Assert.Equal(Tier.Must, v.Tier);
        Assert.Contains("V_HEVC_LEVEL", v.Hits);
        Assert.True(RuleEvaluator.ShouldTranscode(v, Rules));
    }

    [Fact]
    public void HdHevcLevelAboveLimitIsRealtimeAndNotTranscodedByDefault()
    {
        var v = RuleEvaluator.Evaluate(Build.Hd(level: 156), Rules);
        Assert.Equal(Tier.Realtime, v.Tier);
        Assert.False(RuleEvaluator.ShouldTranscode(v, Rules));
    }

    [Fact]
    public void CompliantUhdIsNone()
    {
        var v = RuleEvaluator.Evaluate(Build.Uhd(level: 153, audio: "aac"), Rules);
        Assert.Equal(Tier.None, v.Tier);
        Assert.Empty(v.Hits);
    }

    [Fact]
    public void DolbyVisionProfile5IsMust()
    {
        var f = Build.Uhd(range: "DOVI", transfer: "smpte2084");
        f.Video!.DvProfile = 5;
        f.Video.DvBlCompatId = 0;
        f.Video.RpuPresent = true;
        var v = RuleEvaluator.Evaluate(f, Rules);
        Assert.Equal(Tier.Must, v.Tier);
        Assert.Contains("V_DOVI_P5", v.Hits);
    }

    [Fact]
    public void DolbyVisionProfile8WithRpuIsMust()
    {
        var f = Build.Uhd(range: "DOVIWithHDR10");
        f.Video!.DvProfile = 8;
        f.Video.DvBlCompatId = 1;
        f.Video.RpuPresent = true;
        var v = RuleEvaluator.Evaluate(f, Rules);
        Assert.Contains("V_DOVI_RPU", v.Hits);
        Assert.DoesNotContain("V_DOVI_P5", v.Hits);
        Assert.Equal(Tier.Must, v.Tier);
    }

    [Fact]
    public void GraphicOnlySubtitlesWithoutExternalIsMust()
    {
        var f = Build.Uhd(audio: "aac");
        f.Subtitles.Clear();
        f.Subtitles.Add(new SubtitleFacts { Codec = "PGSSUB", Language = "chi" });
        var v = RuleEvaluator.Evaluate(f, Rules);
        Assert.Equal(Tier.Must, v.Tier);
        Assert.Equal(new[] { "S_GRAPHIC_ONLY" }, v.Hits);

        f.Subtitles.Add(new SubtitleFacts { Codec = "subrip", IsText = true, IsExternal = true });
        Assert.Equal(Tier.None, RuleEvaluator.Evaluate(f, Rules).Tier);
    }

    [Fact]
    public void AudioOnlyProblemIsRealtimeEvenAt4K()
    {
        var v = RuleEvaluator.Evaluate(Build.Uhd(audio: "dts"), Rules);
        Assert.Equal(Tier.Realtime, v.Tier);
        Assert.Equal(new[] { "A_NO_DIRECT" }, v.Hits);
    }

    [Fact]
    public void H264TenBitIsVideoRule()
    {
        var v = RuleEvaluator.Evaluate(Build.Hd(codec: "h264", level: 41, profile: "High 10", bitDepth: 10, pix: "yuv420p10le"), Rules);
        Assert.Contains("V_H264_10BIT", v.Hits);
        Assert.Equal(Tier.Realtime, v.Tier);
    }

    [Fact]
    public void UnsupportedCodecIsVideoRule()
    {
        var f = Build.Uhd(audio: "aac");
        f.Video!.Codec = "vc1";
        var v = RuleEvaluator.Evaluate(f, Rules);
        Assert.Contains("V_CODEC", v.Hits);
        Assert.Equal(Tier.Must, v.Tier);
    }

    [Fact]
    public void MissingStreamInfoIsUnknown()
    {
        var f = Build.Uhd();
        f.Video = null;
        Assert.Equal(Tier.Unknown, RuleEvaluator.Evaluate(f, Rules).Tier);
    }

    [Fact]
    public void IsoIsUnsupported()
    {
        var v = RuleEvaluator.Evaluate(Build.Uhd(path: "/media/videostation/Movies/X/X.ISO"), Rules);
        Assert.Equal(Tier.Unsupported, v.Tier);
    }

    [Fact]
    public void RealtimeTierCanBeEnabledByRulesJson()
    {
        var rules = RuleSet.Load("{\"transcode_tiers\":[\"must\",\"realtime\"]}");
        Assert.True(RuleEvaluator.ShouldTranscode(RuleEvaluator.Evaluate(Build.Hd(level: 156), rules), rules));
        Assert.Equal(153, rules.HevcMaxLevel); // 没写的字段保持默认
    }

    [Fact]
    public void InvalidRulesAreRejected()
    {
        Assert.Throws<ArgumentException>(() => RuleSet.Load("{\"transcode_tiers\":[\"everything\"]}"));
        Assert.Throws<ArgumentException>(() => RuleSet.Load("{\"targets\":{\"bitrate_kbps\":{\"2160\":35000}}}"));
    }
}
