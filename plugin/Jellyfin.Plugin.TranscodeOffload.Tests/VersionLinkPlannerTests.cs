using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

public class VersionLinkPlannerTests
{
    private static LinkFacts F(bool src = true, bool outp = true, bool same = false, bool listed = false,
                               bool srcAlt = false, bool outAlt = false, bool preferOutput = true, bool defaultOutput = false)
        => new()
        {
            SourceFound = src, OutputFound = outp, SameItem = same, OutputListedBySource = listed,
            SourceIsAlternateOfOther = srcAlt, OutputIsAlternateOfOther = outAlt, PreferOutputPrimary = preferOutput,
            DefaultIsOutput = defaultOutput,
        };

    [Fact]
    public void SourceMissing() => Assert.Equal(LinkDecision.SourceMissing, VersionLinkPlanner.Decide(F(src: false)));

    [Fact]
    public void RenamedSourceNotIndexedYetWaits()
        => Assert.Equal(LinkDecision.Wait, VersionLinkPlanner.Decide(new LinkFacts { SourceFound = false, SourceFileExists = true, OutputFound = true, PreferOutputPrimary = true }));

    [Fact]
    public void OutputNotIndexedYetWaits() => Assert.Equal(LinkDecision.Wait, VersionLinkPlanner.Decide(F(outp: false)));

    [Fact]
    public void JellyfinFilenameGroupingIsNotLinkedAgain()
    {
        // 文件名多版本：成品不是单独条目，但出现在原片的版本列表里；主版本是成品 → 不再加链接
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(F(outp: false, listed: true, defaultOutput: true)));
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(F(same: true, defaultOutput: true)));
    }

    [Fact]
    public void FilenameGroupingWithSourceAsDefaultIsOnlyFlagged()
    {
        // 按文件名归组后默认播的不是成品（原片与文件夹同名，或不同名但排序在前）：Owner 已接受，只标记
        Assert.Equal(LinkDecision.GroupedSourceDefault, VersionLinkPlanner.Decide(F(outp: false, listed: true)));
        Assert.Equal(LinkDecision.GroupedSourceDefault, VersionLinkPlanner.Decide(F(same: true)));
        // 配置成「原片当默认」时按原样接受
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(F(listed: true, preferOutput: false)));
    }

    [Fact]
    public void OutputBecomesPrimaryByDefault()
    {
        Assert.Equal(LinkDecision.LinkOutputPrimary, VersionLinkPlanner.Decide(F()));
        Assert.Equal(LinkDecision.LinkSourcePrimary, VersionLinkPlanner.Decide(F(preferOutput: false)));
    }

    [Fact]
    public void ForeignGroupsAreNotTouched()
    {
        Assert.Equal(LinkDecision.Conflict, VersionLinkPlanner.Decide(F(srcAlt: true)));
        Assert.Equal(LinkDecision.Conflict, VersionLinkPlanner.Decide(F(outAlt: true)));
    }

    // ------------------------------------------------------------------ M-832：按现状算事实（原片可能是备用版本）

    private const string Dir = "/media/videostation/Movies/狙击手 (2022)/";
    private const string SrcPath = Dir + "狙击手 (2022).mkv";
    private const string OutPath = Dir + "狙击手 (2022) - 2160p HEVC SDR.mp4";

    private static readonly Guid SrcId = Guid.NewGuid();
    private static readonly Guid OutId = Guid.NewGuid();

    private static VersionNode Src(Guid? primary = null) => new() { Id = SrcId, Path = SrcPath, PrimaryVersionId = primary };
    private static VersionNode Out(Guid? primary = null) => new() { Id = OutId, Path = OutPath, PrimaryVersionId = primary };

    private static LinkFacts Facts(VersionNode? src, VersionNode? outp, VersionNode? head, VersionNode[] group, bool preferOutput = true)
        => VersionLinkPlanner.Facts(OutPath, src, outp, head, group, sourceFileExists: true, preferOutputPrimary: preferOutput);

    [Fact]
    public void OutputPrimaryLinkedByPluginIsGrouped()
    {
        // 插件按 PreferOutputAsDefault 挂的：成品当主版本，原片 PrimaryVersionId = 成品。组主版本是成品，版本列表里有原片和成品
        var src = Src(primary: OutId);
        var outp = Out();
        var f = Facts(src, outp, head: outp, group: new[] { outp, src });

        Assert.True(f.SourceFound);
        Assert.True(f.OutputListedBySource);
        Assert.True(f.DefaultIsOutput);
        Assert.False(f.SourceIsAlternateOfOther); // 原片是成品的备用版本，不算「属于别的组」
        Assert.True(VersionLinkPlanner.IsGrouped(f));
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public void JellyfinFilenameGroupingWithOutputPrimaryIsGrouped()
    {
        // Jellyfin 扫库按文件名归组、排序让成品当主版本（日志「Demoting old primary … to alternate of new primary」）：
        // 原片是成品的本地备用版本。开着或关着 PreferOutputAsDefault 都算完成，不再等扫库
        var src = Src(primary: OutId);
        var outp = Out();
        var group = new[] { outp, src };

        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(Facts(src, outp, outp, group)));
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(Facts(src, outp, outp, group, preferOutput: false)));

        // 同一目录还有第三个文件、主版本是它：原片、成品都是它的备用版本，也算同组（默认播的不是成品 → 只标记）
        var thirdId = Guid.NewGuid();
        var third = new VersionNode { Id = thirdId, Path = Dir + "狙击手 (2022) - 1080p.mkv" };
        var f3 = Facts(Src(primary: thirdId), Out(primary: thirdId), third, new[] { third, Src(primary: thirdId), Out(primary: thirdId) });
        Assert.True(VersionLinkPlanner.IsGrouped(f3));
        Assert.Equal(LinkDecision.GroupedSourceDefault, VersionLinkPlanner.Decide(f3));
    }

    [Fact]
    public void ReconcileKeepsDoneWhenSourceIsAlternate()
    {
        // 每天 04:00 对账：原片是备用版本、成品当主版本，链接还在，不退回 AwaitingLink；默认播放已是成品，不补 default_is_source
        var src = Src(primary: OutId);
        var outp = Out();
        var f = Facts(src, outp, outp, new[] { outp, src });

        Assert.True(VersionLinkPlanner.IsGrouped(f));
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public void SourceHiddenByFindByPathWasTheBug()
    {
        // 修之前：按路径查不到备用版本的原片 → 原片文件还在 → 一直 Wait（每小时触发扫库），对账判成「链接丢了」
        var f = Facts(src: null, outp: Out(), head: null, group: Array.Empty<VersionNode>());
        Assert.False(VersionLinkPlanner.IsGrouped(f));
        Assert.Equal(LinkDecision.Wait, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public void SourcePrimaryBehaviourUnchanged()
    {
        // 原片当主版本（现有 24 单的情况）：组主版本是原片，版本列表里有成品
        var src = Src();
        var outp = Out(primary: SrcId);
        var group = new[] { src, outp };

        var f = Facts(src, outp, src, group);
        Assert.True(VersionLinkPlanner.IsGrouped(f));
        Assert.False(f.DefaultIsOutput);
        Assert.False(f.OutputIsAlternateOfOther);
        Assert.Equal(LinkDecision.GroupedSourceDefault, VersionLinkPlanner.Decide(f));
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(Facts(src, outp, src, group, preferOutput: false)));

        // 成品还是单独条目、没归组：照旧去挂
        Assert.Equal(LinkDecision.LinkOutputPrimary, VersionLinkPlanner.Decide(Facts(Src(), Out(), Src(), new[] { Src() })));
        Assert.Equal(LinkDecision.LinkSourcePrimary, VersionLinkPlanner.Decide(Facts(Src(), Out(), Src(), new[] { Src() }, preferOutput: false)));

        // 成品还没进库：等
        Assert.Equal(LinkDecision.Wait, VersionLinkPlanner.Decide(Facts(Src(), null, Src(), new[] { Src() })));
    }

    [Fact]
    public void SourceInForeignGroupIsStillConflict()
    {
        // 原片是别的条目（不是成品）的备用版本、组里没有成品：不碰，判冲突
        var otherId = Guid.NewGuid();
        var other = new VersionNode { Id = otherId, Path = Dir + "别的版本.mkv" };
        var src = Src(primary: otherId);
        var f = Facts(src, Out(), other, new[] { other, src });

        Assert.False(VersionLinkPlanner.IsGrouped(f));
        Assert.True(f.SourceIsAlternateOfOther);
        Assert.Equal(LinkDecision.Conflict, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public void MergeLinkIdsCarriesOverAndDeduplicates()
    {
        Guid a = Guid.NewGuid(), b = Guid.NewGuid(), c = Guid.NewGuid(), d = Guid.NewGuid();
        var ids = VersionLinkPlanner.MergeLinkIds(a, new Guid?[] { c, null, a }, b, new Guid?[] { c, d, Guid.Empty });
        Assert.Equal(new[] { c, b, d }, ids);
    }
}
