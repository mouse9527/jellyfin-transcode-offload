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
    [InlineData(LinkJournal.RefsPlanned)]
    [InlineData(LinkJournal.Rerouted)]
    public void UnfinishedStepsAreInterrupted(string step)
    {
        var j = J(step);
        Assert.True(j.Interrupted);
        Assert.Equal(LinkAudit.Interrupted, LinkAudit.Check(j, S(), S()).Status);
    }

    [Fact]
    public void RecordedReferencesAreAudited()
    {
        var playlist = Guid.NewGuid();
        var boxset = Guid.NewGuid();
        var j = J(LinkJournal.Done);
        j.Refs.Add(RefEdits.Plan(playlist, "周末", new Guid?[] { Other, A }, g => g, A, P)!);
        j.Refs.Add(RefEdits.Plan(boxset, "合集", new Guid?[] { A, P }, g => g, A, P)!);

        var done = new Dictionary<Guid, IReadOnlyList<Guid?>?> { [playlist] = new Guid?[] { Other, P }, [boxset] = new Guid?[] { P } };
        Assert.Equal(LinkAudit.Linked, LinkAudit.Check(j, S(null, A, Other), S(P), done).Status);

        // 播放列表里还引用着被藏起来的原片
        var bad = new Dictionary<Guid, IReadOnlyList<Guid?>?> { [playlist] = new Guid?[] { A, P }, [boxset] = new Guid?[] { P } };
        var (status, problems) = LinkAudit.Check(j, S(null, A, Other), S(P), bad);
        Assert.Equal(LinkAudit.Mismatch, status);
        Assert.Single(problems);

        // 撤销后：两个父条目都回到改前的样子才算恢复
        j.Step = LinkJournal.RolledBack;
        var restored = new Dictionary<Guid, IReadOnlyList<Guid?>?> { [playlist] = new Guid?[] { Other, A }, [boxset] = new Guid?[] { A, P } };
        Assert.Equal(LinkAudit.Restored, LinkAudit.Check(j, S(), S(null, Other), restored).Status);
        var notRestored = new Dictionary<Guid, IReadOnlyList<Guid?>?> { [playlist] = new Guid?[] { Other, P }, [boxset] = new Guid?[] { A, P } };
        Assert.Equal(LinkAudit.Mismatch, LinkAudit.Check(j, S(), S(null, Other), notRestored).Status);

        // 链接后被用户改过、认不出：报需人工核对，不能报 restored
        var edited = new Dictionary<Guid, IReadOnlyList<Guid?>?> { [playlist] = new Guid?[] { Other, P, P }, [boxset] = new Guid?[] { A, P } };
        Assert.Equal(LinkAudit.NeedsManualCheck, LinkAudit.Check(j, S(), S(null, Other), edited).Status);
    }

    [Fact]
    public void MissingItemsAreReported()
    {
        var (status, problems) = LinkAudit.Check(J(LinkJournal.Done), new VersionState { Exists = false }, S(P));
        Assert.Equal(LinkAudit.Missing, status);
        Assert.Single(problems);
    }
}
