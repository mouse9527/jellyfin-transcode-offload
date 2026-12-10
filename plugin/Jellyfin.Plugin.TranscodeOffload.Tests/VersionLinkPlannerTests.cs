using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

public class VersionLinkPlannerTests
{
    private static LinkFacts F(bool src = true, bool outp = true, bool same = false, bool listed = false,
                               bool srcAlt = false, bool outAlt = false, bool preferOutput = true, bool defaultOutput = false,
                               bool sourceNamedAsFolder = false)
        => new()
        {
            SourceFound = src, OutputFound = outp, SameItem = same, OutputListedBySource = listed,
            SourceIsAlternateOfOther = srcAlt, OutputIsAlternateOfOther = outAlt, PreferOutputPrimary = preferOutput,
            DefaultIsOutput = defaultOutput, DefaultIsSourceNamedAsFolder = sourceNamedAsFolder,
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
    public void FilenameGroupingWithSourceAsDefaultIsNotDone()
    {
        // 原片文件名 = 文件夹名时 12.4 让原片当主版本，默认会播原片：Owner 批准的例外，只标记
        Assert.Equal(LinkDecision.GroupedSourceDefault, VersionLinkPlanner.Decide(F(outp: false, listed: true, sourceNamedAsFolder: true)));
        Assert.Equal(LinkDecision.GroupedSourceDefault, VersionLinkPlanner.Decide(F(same: true, sourceNamedAsFolder: true)));
        // 原片和文件夹不同名（比如原片名带 2160p 排在成品前面）：不在例外里
        Assert.Equal(LinkDecision.GroupedDefaultNotOutput, VersionLinkPlanner.Decide(F(outp: false, listed: true)));
        Assert.Equal(LinkDecision.GroupedDefaultNotOutput, VersionLinkPlanner.Decide(F(same: true)));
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

    [Fact]
    public void MergeLinkIdsCarriesOverAndDeduplicates()
    {
        Guid a = Guid.NewGuid(), b = Guid.NewGuid(), c = Guid.NewGuid(), d = Guid.NewGuid();
        var ids = VersionLinkPlanner.MergeLinkIds(a, new Guid?[] { c, null, a }, b, new Guid?[] { c, d, Guid.Empty });
        Assert.Equal(new[] { c, b, d }, ids);
    }
}
