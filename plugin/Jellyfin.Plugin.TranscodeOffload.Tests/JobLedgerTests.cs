using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

public sealed class JobLedgerTests : IDisposable
{
    private readonly string _dir = Path.Combine(Path.GetTempPath(), "tow-ledger-" + Guid.NewGuid().ToString("N"));

    public void Dispose()
    {
        if (Directory.Exists(_dir))
        {
            Directory.Delete(_dir, true);
        }
    }

    [Fact]
    public void KeyIsStableAndJobIdMatchesApiPattern()
    {
        var k = JobLedger.KeyFor(Build.MoviePath, "2160p HEVC HDR10");
        Assert.Equal(k, JobLedger.KeyFor(Build.MoviePath, "2160p HEVC HDR10"));
        Assert.NotEqual(k, JobLedger.KeyFor(Build.MoviePath, "1080p HEVC SDR"));
        Assert.Matches("^[0-9a-f]{16}$", k);
        Assert.Matches("^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", JobLedger.JobIdFor(k, 3));
    }

    [Fact]
    public void SurvivesRestart()
    {
        var path = Path.Combine(_dir, "ledger.json");
        var ledger = new JobLedger(path);
        var e = Build.Entry();
        e.State = EntryState.RetryWait;
        e.NextActionUtc = new DateTime(2026, 12, 10, 9, 0, 0, DateTimeKind.Utc);
        ledger.Upsert(e);
        ledger.SetFlag("/m/x.iso", "unsupported_container", new[] { "UNSUPPORTED_CONTAINER" }, DateTime.UtcNow);
        ledger.Save();
        Assert.Contains("\"RetryWait\"", File.ReadAllText(path), StringComparison.Ordinal);

        var again = new JobLedger(path);
        var got = again.FindBySource(Build.MoviePath)!;
        Assert.Equal((EntryState.RetryWait, e.JobId, e.NextActionUtc), (got.State, got.JobId, got.NextActionUtc));
        Assert.Equal("hdr10", got.Target.Video.DynamicRange);
        Assert.Single(again.Snapshot().Flags);
    }

    [Fact]
    public void UpsertReplacesByKeyAndSnapshotIsACopy()
    {
        var ledger = new JobLedger(Path.Combine(_dir, "l.json"));
        ledger.Upsert(Build.Entry());
        var e2 = Build.Entry(attempt: 2);
        ledger.Upsert(e2);
        Assert.Single(ledger.Entries());
        Assert.Equal(2, ledger.Find(e2.Key)!.Attempt);

        var snap = ledger.Snapshot();
        snap.Entries[0].Attempt = 99;
        Assert.Equal(2, ledger.Find(e2.Key)!.Attempt);
    }

    [Fact]
    public void LinkJournalSurvivesRestart()
    {
        var path = Path.Combine(_dir, "j.json");
        var ledger = new JobLedger(path);
        var e = Build.Entry();
        var a = Guid.NewGuid();
        e.Link = new LinkJournal
        {
            Mode = "output_primary", PrimaryId = Guid.NewGuid(), AlternateId = a, AlternatePrevLinks = { Guid.NewGuid() },
            Step = LinkJournal.RefsPlanned,
            Refs = { new RefChange { ParentId = Guid.NewGuid(), ParentName = "周末", Kind = RefChange.DroppedKind, Indexes = { 2, 5 } } },
        };
        ledger.Upsert(e);
        ledger.Save();

        var again = new JobLedger(path);
        again.Load();
        var j = again.Find(e.Key)!.Link!;
        Assert.Equal(LinkJournal.RefsPlanned, j.Step);
        Assert.Equal(a, j.AlternateId);
        Assert.Single(j.AlternatePrevLinks);
        Assert.True(j.Interrupted);
        var r = Assert.Single(j.Refs);
        Assert.Equal((RefChange.DroppedKind, "周末", false), (r.Kind, r.ParentName, r.Applied));
        Assert.Equal(new[] { 2, 5 }, r.Indexes);
    }

    [Fact]
    public void FlagsCanBeCleared()
    {
        var ledger = new JobLedger(Path.Combine(_dir, "f.json"));
        ledger.SetFlag("/m/a.mkv", "no_stream_info", Array.Empty<string>(), DateTime.UtcNow);
        ledger.SetFlag("/m/a.mkv", "hlg_not_supported", Array.Empty<string>(), DateTime.UtcNow);
        Assert.Equal("hlg_not_supported", Assert.Single(ledger.Snapshot().Flags).Reason);
        ledger.ClearFlag("/m/a.mkv");
        Assert.Empty(ledger.Snapshot().Flags);
    }
}
