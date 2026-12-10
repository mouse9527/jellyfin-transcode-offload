using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

public class LinkAuditTests
{
    private static readonly Guid P = Guid.NewGuid();
    private static readonly Guid A = Guid.NewGuid();
    private static readonly Guid Other = Guid.NewGuid();

    private static LinkJournal J(string step, string mode = "output_primary") => new()
    {
        Mode = mode, PrimaryId = P, AlternateId = A, PrimaryPath = "/m/out.mp4", AlternatePath = "/m/src.mkv",
        AlternatePrevLinks = { Other }, Step = step,
    };

    private static VersionState S(Guid? primaryVersionId = null, params Guid[] links)
        => new() { Exists = true, PrimaryVersionId = primaryVersionId, LinkedIds = links };

    [Fact]
    public void LinkedIsConsistent()
    {
        var (status, problems) = LinkAudit.Check(J(LinkJournal.Done), S(null, A, Other), S(P));
        Assert.Equal(LinkAudit.Linked, status);
        Assert.Empty(problems);
    }

    [Fact]
    public void LinkedButAlternateDetachedIsMismatch()
    {
        var (status, problems) = LinkAudit.Check(J(LinkJournal.Done), S(null, A), S());
        Assert.Equal(LinkAudit.Mismatch, status);
        Assert.Single(problems);
    }

    [Fact]
    public void RolledBackRestoresPreviousState()
    {
        // 原样：主版本（成品）没有链接；备用版本（原片）独立、带着自己原来的链接
        Assert.Equal(LinkAudit.Restored, LinkAudit.Check(J(LinkJournal.RolledBack), S(), S(null, Other)).Status);
        var (status, problems) = LinkAudit.Check(J(LinkJournal.RolledBack), S(null, A), S(P, Other));
        Assert.Equal(LinkAudit.Mismatch, status);
        Assert.Equal(2, problems.Count);
    }

    [Theory]
    [InlineData(LinkJournal.Started)]
    [InlineData(LinkJournal.PrimarySaved)]
    [InlineData(LinkJournal.Moved)]
    [InlineData(LinkJournal.AlternateSaved)]
    [InlineData(LinkJournal.Rerouted)]
    public void UnfinishedStepsAreInterrupted(string step)
    {
        var j = J(step);
        Assert.True(j.Interrupted);
        Assert.Equal(LinkAudit.Interrupted, LinkAudit.Check(j, S(), S()).Status);
    }

    [Fact]
    public void RerouteBackOnlyWhenSourceWasHiddenAndReferencesMoved()
    {
        Assert.True(J(LinkJournal.Done).NeedsRerouteBack);
        Assert.True(J(LinkJournal.Rerouted).NeedsRerouteBack);
        Assert.False(J(LinkJournal.AlternateSaved).NeedsRerouteBack);
        Assert.False(J(LinkJournal.Done, "source_primary").NeedsRerouteBack);
    }

    [Fact]
    public void MissingItemsAreReported()
    {
        var (status, problems) = LinkAudit.Check(J(LinkJournal.Done), new VersionState { Exists = false }, S(P));
        Assert.Equal(LinkAudit.Missing, status);
        Assert.Single(problems);
    }
}
