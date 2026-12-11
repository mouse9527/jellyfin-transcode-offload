using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>M-776：播放时按客户端能力选版本的排序规则。</summary>
public class DirectPlayOrderTests
{
    private sealed record S(string Name, bool Direct, bool Output);

    private static readonly S Source = new("原片", false, false);

    private static List<string>? Run(params S[] list)
        => DirectPlayOrder.Reorder(list, s => s.Direct, s => s.Output)?.Select(s => s.Name).ToList();

    [Fact]
    public void OnlyTranscodedVersionDirectPlays_ItIsChosen()
    {
        // 被点的原片钉在第一位但这台设备放不了，成品能直放 → 成品排第一
        Assert.Equal(new[] { "成品", "原片" }, Run(Source, new S("成品", true, true)));
    }

    [Fact]
    public void BothDirectPlay_OriginalChosen()
    {
        // 第一个就能直放：不动（不管它是原片还是成品）
        Assert.Null(Run(new S("原片", true, false), new S("成品", true, true)));
        Assert.Null(Run(new S("成品", true, true), new S("原片", true, false)));

        // 第一个不能直放、后面原片和成品都能直放：原片优先
        Assert.Equal(
            new[] { "原片", "成品", "旧成品" },
            Run(new S("旧成品", false, true), new S("成品", true, true), new S("原片", true, false)));
    }

    [Fact]
    public void NoneDirectPlays_OrderUnchanged()
    {
        Assert.Null(Run(Source, new S("成品", false, true)));
        Assert.Null(Run(new S("成品", false, true), Source));
    }

    [Fact]
    public void SingleOrEmptyListUnchanged()
    {
        Assert.Null(Run(new S("原片", false, false)));
        Assert.Null(Run());
    }

    [Fact]
    public void RestKeepsRelativeOrder()
    {
        // 能直放的按原顺序在前；不能直放的（原片、X）按原顺序跟在后面
        Assert.Equal(
            new[] { "成品A", "成品B", "原片", "X" },
            Run(Source, new S("成品A", true, true), new S("X", false, true), new S("成品B", true, true)));
    }

    [Theory]
    [InlineData("/media/Movies/流浪地球2 (2023)/流浪地球2 (2023) - 2160p HEVC HDR10.mp4", true)]
    [InlineData("/media/Movies/Foo (2020)/Foo (2020) - 1080p HEVC SDR.mp4", true)]
    [InlineData("/media/Movies/Foo (2020)/Foo (2020).mkv", false)]
    [InlineData("/media/Movies/Foo (2020)/Foo (2020) - 2160p REMUX.mkv", false)]
    [InlineData("", false)]
    [InlineData(null, false)]
    public void OutputIsRecognisedByNamingRule(string? path, bool expected)
        => Assert.Equal(expected, DirectPlayOrder.IsOutputPath(path));
}
