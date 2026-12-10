using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

public class TargetPlannerTests
{
    private static readonly RuleSet Rules = new();

    [Fact]
    public void Uhd10PlansTheM707Spec()
    {
        var p = TargetPlanner.Make(Build.Uhd(level: 156), Rules);
        Assert.True(p.Ok);
        Assert.Equal("2160p HEVC HDR10", p.Label);
        Assert.Equal("流浪地球2 (2023) - 2160p HEVC HDR10", p.Basename);
        var v = p.Target!.Video;
        Assert.Equal(("hevc", "main10", "5.1", 3840, 2160, "hdr10", "cbr", 35000),
                     (v.Codec, v.Profile, v.Level, v.MaxWidth, v.MaxHeight, v.DynamicRange, v.RateControl, v.BitrateKbps));
        Assert.Equal(("aac", 6, 384), (p.Target.Audio.Codec, p.Target.Audio.Channels, p.Target.Audio.BitrateKbps));
        Assert.Equal("sidecar_text", p.Target.Subtitles.Mode);
        Assert.Equal("mp4", p.Target.Container);
    }

    [Fact]
    public void LowBitrateSourceIsNotInflated()
    {
        var p = TargetPlanner.Make(Build.Uhd(bitRate: 20_000_000), Rules);
        Assert.Equal(30000, p.Target!.Video.BitrateKbps);
        p = TargetPlanner.Make(Build.Uhd(bitRate: 1_000_000), Rules);
        Assert.Equal(2000, p.Target!.Video.BitrateKbps);
    }

    [Fact]
    public void HdSdrPlansSdr()
    {
        var p = TargetPlanner.Make(Build.Hd(level: 156), Rules);
        Assert.Equal("1080p HEVC SDR", p.Label);
        Assert.Equal("Foo (2020) - 1080p HEVC SDR", p.Basename);
        Assert.Equal(("main", "4.1", "sdr", 1920, 1080), (p.Target!.Video.Profile, p.Target.Video.Level, p.Target.Video.DynamicRange, p.Target.Video.MaxWidth, p.Target.Video.MaxHeight));
        Assert.Equal((2, 192), (p.Target.Audio.Channels, p.Target.Audio.BitrateKbps));
    }

    [Fact]
    public void DolbyVisionWithHdr10BaseBecomesHdr10()
    {
        var f = Build.Uhd(range: "DOVIWithHDR10");
        f.Video!.DvProfile = 8;
        f.Video.DvBlCompatId = 1;
        Assert.Equal("hdr10", TargetPlanner.Make(f, Rules).Target!.Video.DynamicRange);
    }

    [Fact]
    public void DolbyVisionProfile5AndHlgCannotBePlanned()
    {
        var f = Build.Uhd(range: "DOVI");
        f.Video!.DvProfile = 5;
        f.Video.DvBlCompatId = 0;
        var p = TargetPlanner.Make(f, Rules);
        Assert.False(p.Ok);
        Assert.Equal("dv_p5_no_hdr10_base", p.Reason);

        p = TargetPlanner.Make(Build.Uhd(range: "HLG", transfer: "arib-std-b67"), Rules);
        Assert.False(p.Ok);
        Assert.Equal("hlg_not_supported", p.Reason);
    }

    [Theory]
    [InlineData("/m/Movies/Foo (2020)/Foo (2020) - 2160p REMUX.mkv", "Foo (2020) - 2160p HEVC HDR10")]
    [InlineData("/m/Movies/Foo (2020)/Foo (2020).mkv", "Foo (2020) - 2160p HEVC HDR10")]
    [InlineData("/m/Movies/foo.2020.2160p.mkv", "foo.2020.2160p - 2160p HEVC HDR10")]
    [InlineData("/m/TV/Show/Season 1/Show S01E01.mkv", "Show S01E01 - 2160p HEVC HDR10")]
    public void BasenameFollowsJellyfinVersionNaming(string source, string expected)
        => Assert.Equal(expected, TargetPlanner.Basename(source, "2160p HEVC HDR10"));

    [Theory]
    [InlineData("Foo (2020) - 2160p HEVC HDR10", true)]
    [InlineData("Show S01E01 - 1080p HEVC SDR", true)]
    [InlineData("Foo (2020) - 2160p REMUX", false)]
    [InlineData("Foo (2020) - Phone HDR10", false)]
    public void RecognisesOwnOutputs(string name, bool expected) => Assert.Equal(expected, TargetPlanner.IsOutputName(name));

    [Theory]
    [InlineData(3840, 1608, 2160)]
    [InlineData(3996, 1680, 2160)]
    [InlineData(2560, 1080, 1440)]
    [InlineData(1920, 800, 1080)]
    [InlineData(1280, 534, 720)]
    [InlineData(720, 480, 480)]
    public void ResolutionClasses(int w, int h, int cls) => Assert.Equal(cls, TargetPlanner.ResolutionClass(w, h));
}
