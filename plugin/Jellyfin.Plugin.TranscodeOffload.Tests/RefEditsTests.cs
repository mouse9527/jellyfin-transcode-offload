using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>播放列表 / 合集引用：先记改前改后的样子再改；撤销只在现状和改后一致时还原，认不出就保留现状报人工核对。</summary>
public class RefEditsTests
{
    private static readonly Guid P = Guid.NewGuid(); // 主版本（成品）
    private static readonly Guid A = Guid.NewGuid(); // 被藏起来的版本（原片）
    private static readonly Guid X = Guid.NewGuid();
    private static readonly Guid Y = Guid.NewGuid();

    private sealed record Child(Guid Id, bool Manual = true);

    private static Guid? Id(Child c) => c.Manual ? c.Id : null;

    private static Child WithId(Child c, Guid id) => c with { Id = id };

    private static Child Make(Guid id) => new(id);

    private static Guid[] Ids(IEnumerable<Child> list) => list.Select(c => c.Id).ToArray();

    private static Child[] L(params Guid[] ids) => ids.Select(g => new Child(g)).ToArray();

    // 插件保存父条目后记下的修订时间
    private static readonly DateTime Saved = new(2026, 12, 10, 5, 0, 0, DateTimeKind.Utc);

    private static RefChange PlanSaved(Child[] before)
    {
        var c = RefEdits.Plan(Guid.NewGuid(), "x", before, Id, A, P)!;
        c.AfterSavedUtc = Saved;
        return c;
    }

    [Fact]
    public void PlanRecordsBeforeAfterPositionsAndKind()
    {
        var moved = RefEdits.Plan(Guid.NewGuid(), "周末", L(X, A, Y, A), Id, A, P)!;
        Assert.Equal(RefChange.MovedKind, moved.Kind);
        Assert.Equal(new[] { 1, 3 }, moved.Indexes);
        Assert.Equal(new Guid?[] { X, A, Y, A }, moved.Before);
        Assert.Equal(new Guid?[] { X, P, Y, P }, moved.After);

        var dropped = RefEdits.Plan(Guid.NewGuid(), "合集", L(P, A), Id, A, P)!;
        Assert.Equal(RefChange.DroppedKind, dropped.Kind);
        Assert.Equal(new[] { 1 }, dropped.Indexes);
        Assert.Equal(new Guid?[] { P }, dropped.After);

        Assert.Null(RefEdits.Plan(Guid.NewGuid(), "无关", L(X), Id, A, P));
    }

    [Fact]
    public void ForwardResultMatchesRecordedAfter()
    {
        foreach (var list in new[] { L(X, A, Y), L(P, A, Y), new[] { new Child(A, Manual: false), new Child(A) } })
        {
            var c = RefEdits.Plan(Guid.NewGuid(), "x", list, Id, A, P)!;
            var after = RefEdits.Forward(list, Id, WithId, c, A, P);
            Assert.Equal(c.After, after.Select(Id).ToList());
        }
    }

    [Fact]
    public void NonManualChildrenAreNotTouched()
    {
        var children = new[] { new Child(A, Manual: false), new Child(A) };
        var c = RefEdits.Plan(Guid.NewGuid(), "x", children, Id, A, P)!;
        Assert.Equal(new[] { 1 }, c.Indexes);
        Assert.Equal(new[] { A, P }, Ids(RefEdits.Forward(children, Id, WithId, c, A, P)));
    }

    [Fact]
    public void RestoreUndoesExactlyWhatWasWritten()
    {
        var before = L(X, A, Y, A);
        var c = PlanSaved(before);
        var after = RefEdits.Forward(before, Id, WithId, c, A, P);
        var (outcome, restored) = RefEdits.Restore(after, Id, WithId, Make, c, A, Saved);
        Assert.Equal(RefRestore.Restored, outcome);
        Assert.Equal(new[] { X, A, Y, A }, Ids(restored!));

        // 幂等：已经还原了就不用再保存
        Assert.Equal(RefRestore.AlreadyRestored, RefEdits.Restore(restored!, Id, WithId, Make, c, A, Saved.AddSeconds(1)).Outcome);
    }

    [Fact]
    public void RestoreDroppedInsertsAtOriginalPositions()
    {
        var before = L(A, P, A, Y);
        var c = PlanSaved(before);
        var after = RefEdits.Forward(before, Id, WithId, c, A, P);
        Assert.Equal(new[] { P, Y }, Ids(after));
        var (outcome, restored) = RefEdits.Restore(after, Id, WithId, Make, c, A, Saved);
        Assert.Equal(RefRestore.Restored, outcome);
        Assert.Equal(new[] { A, P, A, Y }, Ids(restored!));
    }

    [Fact]
    public void RestoreBeforeForwardRanChangesNothing()
    {
        // 日志记下了要改的，但还没来得及改就中断：现状就是改之前，不写
        var before = L(X, A);
        var c = RefEdits.Plan(Guid.NewGuid(), "m", before, Id, A, P)!; // 还没保存，AfterSavedUtc 为 null
        Assert.Equal(RefRestore.AlreadyRestored, RefEdits.Restore(before, Id, WithId, Make, c, A, Saved).Outcome);
    }

    [Fact]
    public void UserRemovedOurEntryThenAddedOutputIsLeftForManualCheck()
    {
        // 审查给的场景：插件把 A 换成了 P；用户删掉了这条 P，又自己加了一条 P。
        // 现状和改后的样子不一致，认不出哪条 P 是插件的：不能把用户加的 P 改成原片
        var before = L(X, A, Y);
        var c = PlanSaved(before);
        var userEdited = L(X, Y, P);
        var (outcome, restored) = RefEdits.Restore(userEdited, Id, WithId, Make, c, A, Saved.AddMinutes(5));
        Assert.Equal(RefRestore.NeedsManualCheck, outcome);
        Assert.Null(restored);

        // 只是换了顺序也一样不猜
        Assert.Equal(RefRestore.NeedsManualCheck, RefEdits.Restore(L(Y, P, X), Id, WithId, Make, c, A, Saved.AddMinutes(6)).Outcome);
    }

    [Fact]
    public void UserReaddedSameOutputAtSamePlaceIsLeftForManualCheck()
    {
        // 四审给的场景：列表原来只有原片，插件换成成品；用户删掉这条又手动加回同一个成品 → id 序列和改后一模一样。
        // 只有父条目的修订时间变了：认不出，不能把用户加的成品改成原片
        var before = L(A);
        var c = PlanSaved(before);
        var after = RefEdits.Forward(before, Id, WithId, c, A, P);
        Assert.Equal(c.After, after.Select(Id).ToList());

        var (outcome, restored) = RefEdits.Restore(L(P), Id, WithId, Make, c, A, Saved.AddSeconds(30));
        Assert.Equal(RefRestore.NeedsManualCheck, outcome);
        Assert.Null(restored);

        // 同样的序列、修订时间没变（没人动过）才还原
        Assert.Equal(RefRestore.Restored, RefEdits.Restore(L(P), Id, WithId, Make, c, A, Saved).Outcome);
    }

    [Fact]
    public void UnknownRevisionIsNeverRestoredAutomatically()
    {
        // 保存了父条目但没来得及把修订时间记进日志就中断：现状是改后的样子也不自动还原
        var c = RefEdits.Plan(Guid.NewGuid(), "x", L(X, A), Id, A, P)!;
        Assert.Null(c.AfterSavedUtc);
        Assert.Equal(RefRestore.NeedsManualCheck, RefEdits.Restore(L(X, P), Id, WithId, Make, c, A, Saved).Outcome);
    }

    [Fact]
    public void AuditDistinguishesRestoredUnrestoredAndUnknown()
    {
        var c = RefEdits.Plan(Guid.NewGuid(), "周末", L(X, A), Id, A, P)!;
        Assert.Equal(((string?)null, false), RefEdits.Check(c, LinkJournal.RolledBack, new Guid?[] { X, A }, A));
        Assert.False(RefEdits.Check(c, LinkJournal.RolledBack, new Guid?[] { X, P }, A).Manual);
        Assert.NotNull(RefEdits.Check(c, LinkJournal.RolledBack, new Guid?[] { X, P }, A).Problem);
        c.NeedsManualCheck = true; // 撤销时认不出、保留了改后的样子
        Assert.True(RefEdits.Check(c, LinkJournal.RolledBack, new Guid?[] { X, P }, A).Manual);
        var unknown = RefEdits.Check(c, LinkJournal.RolledBack, new Guid?[] { X, A, P }, A);
        Assert.True(unknown.Manual);
        Assert.Contains("人工核对", unknown.Problem);
        Assert.True(RefEdits.Check(c, LinkJournal.RolledBack, null, A).Manual);
    }
}
