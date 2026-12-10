using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>播放列表 / 合集引用：先记位置和改法，再改；撤销只还原记下的、按现状补足数量。</summary>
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

    [Fact]
    public void PlanRecordsPositionsAndKind()
    {
        var moved = RefEdits.Plan(Guid.NewGuid(), "周末", new[] { new Child(X), new Child(A), new Child(Y), new Child(A) }, Id, A, P)!;
        Assert.Equal(RefChange.MovedKind, moved.Kind);
        Assert.Equal(new[] { 1, 3 }, moved.Indexes);

        var dropped = RefEdits.Plan(Guid.NewGuid(), "合集", new[] { new Child(P), new Child(A) }, Id, A, P)!;
        Assert.Equal(RefChange.DroppedKind, dropped.Kind);
        Assert.Equal(new[] { 1 }, dropped.Indexes);

        Assert.Null(RefEdits.Plan(Guid.NewGuid(), "无关", new[] { new Child(X) }, Id, A, P));
    }

    [Fact]
    public void NonManualChildrenAreNotTouched()
    {
        // 不是手动加入的子项（比如 shortcut）不算引用，也不改
        var children = new[] { new Child(A, Manual: false), new Child(A) };
        var c = RefEdits.Plan(Guid.NewGuid(), "x", children, Id, A, P)!;
        Assert.Equal(new[] { 1 }, c.Indexes);
        var after = RefEdits.Forward(children, Id, WithId, c, A, P);
        Assert.Equal(new[] { A, P }, Ids(after));
    }

    [Fact]
    public void ForwardMovesOrDrops()
    {
        var list = new[] { new Child(X), new Child(A), new Child(Y) };
        var moved = RefEdits.Plan(Guid.NewGuid(), "m", list, Id, A, P)!;
        Assert.Equal(new[] { X, P, Y }, Ids(RefEdits.Forward(list, Id, WithId, moved, A, P)));

        var withPrimary = new[] { new Child(P), new Child(A), new Child(Y) };
        var dropped = RefEdits.Plan(Guid.NewGuid(), "d", withPrimary, Id, A, P)!;
        Assert.Equal(new[] { P, Y }, Ids(RefEdits.Forward(withPrimary, Id, WithId, dropped, A, P)));
    }

    [Fact]
    public void RestoreMovedOnlyPutsBackWhatWasChanged()
    {
        var before = new[] { new Child(X), new Child(A), new Child(Y) };
        var c = RefEdits.Plan(Guid.NewGuid(), "m", before, Id, A, P)!;
        var after = RefEdits.Forward(before, Id, WithId, c, A, P);

        // 之后用户自己又把成品加到了列表末尾：撤销只换回原来那一条，用户加的成品留着
        after.Add(new Child(P));
        var restored = RefEdits.Restore(after, Id, WithId, Make, c, P, A)!;
        Assert.Equal(new[] { X, A, Y, P }, Ids(restored));

        // 幂等：已经还原了就不用再保存
        Assert.Null(RefEdits.Restore(restored, Id, WithId, Make, c, P, A));
    }

    [Fact]
    public void RestoreDroppedInsertsAtOriginalPosition()
    {
        var before = new[] { new Child(P), new Child(A), new Child(Y) };
        var c = RefEdits.Plan(Guid.NewGuid(), "d", before, Id, A, P)!;
        var after = RefEdits.Forward(before, Id, WithId, c, A, P);
        var restored = RefEdits.Restore(after, Id, WithId, Make, c, P, A)!;
        Assert.Equal(new[] { P, A, Y }, Ids(restored));
        Assert.Null(RefEdits.Restore(restored, Id, WithId, Make, c, P, A));
    }

    [Fact]
    public void RestoreBeforeForwardRanChangesNothing()
    {
        // 日志记下了要改的，但还没来得及改就中断：撤销时现状已经是原样，不写
        var before = new[] { new Child(X), new Child(A) };
        var c = RefEdits.Plan(Guid.NewGuid(), "m", before, Id, A, P)!;
        Assert.Null(RefEdits.Restore(before, Id, WithId, Make, c, P, A));
    }

    [Fact]
    public void UnrelatedParentsKeepTheirReferencesToOutput()
    {
        // 别的播放列表本来就引用成品（不在日志里）：撤销只看日志里的父条目，这里不会被调用；
        // 就算对它调用，没有记录的位置也只按记下的数量补，不会把所有成品引用都改回原片
        var c = new RefChange { Kind = RefChange.MovedKind, Indexes = { 0 } };
        var other = new[] { new Child(P), new Child(P), new Child(P) };
        var restored = RefEdits.Restore(other, Id, WithId, Make, c, P, A)!;
        Assert.Equal(new[] { A, P, P }, Ids(restored));
    }
}
