using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>原片改名后台账按大小在原目录里找回原片。</summary>
public class SourceRelocatorTests
{
    private const string Dir = "/media/videostation/Movies/流浪地球2 (2023)";

    private static LedgerEntry E()
    {
        var e = Build.Entry();
        e.SourcePath = Dir + "/流浪地球2 (2023).mkv";
        e.SourceSize = 80_000_000_000;
        e.SourceFileId = "0:52/1001";
        e.ExpectedOutputPath = Dir + "/流浪地球2 (2023) - 2160p HEVC HDR10.mp4";
        return e;
    }

    private static SourceCandidate C(string name, long size, string? id = "0:52/1001") => new() { Path = Dir + "/" + name, SizeBytes = size, FileId = id };

    private static readonly HashSet<string> NoneTaken = new();

    [Fact]
    public void RenamedSourceIsFoundBySize()
    {
        var (status, path) = SourceRelocator.Pick(E(), new[]
        {
            C("流浪地球2 (2023) - 原片.mkv", 80_000_000_000),
            C("流浪地球2 (2023) - 2160p HEVC HDR10.mp4", 9_000_000_000),
            C("流浪地球2 (2023).chi.srt", 80_000_000_000),
        }, NoneTaken);
        Assert.Equal(SourceRelocator.Found, status);
        Assert.Equal(Dir + "/流浪地球2 (2023) - 原片.mkv", path);
    }

    [Fact]
    public void OurOutputAndOtherEntriesAreNotCandidates()
    {
        var e = E();
        var taken = new HashSet<string> { Dir + "/另一部.mkv" };
        var (status, _) = SourceRelocator.Pick(e, new[]
        {
            C("流浪地球2 (2023) - 2160p HEVC HDR10.mp4", 80_000_000_000), // 成品（哪怕大小一样）
            C("流浪地球2 (2023) - 1080p HEVC SDR.mp4", 80_000_000_000),   // 别的成品名
            C("另一部.mkv", 80_000_000_000),                                // 台账里别的条目用着
        }, taken);
        Assert.Equal(SourceRelocator.None, status);
    }

    [Fact]
    public void TwoHardLinksOfTheSameFileAreAmbiguous()
    {
        var (status, path) = SourceRelocator.Pick(E(), new[]
        {
            C("流浪地球2 (2023) - 原片.mkv", 80_000_000_000),
            C("流浪地球2 (2023) - 备份.mkv", 80_000_000_000),
        }, NoneTaken);
        Assert.Equal((SourceRelocator.Ambiguous, (string?)null), (status, path));
    }

    [Fact]
    public void SameSizeButDifferentFileIsNotTakenForTheSource()
    {
        // 审查给的场景：原片被移出目录，剩下一份同样大小的别的视频——身份不同，不能认成原片
        var (status, path) = SourceRelocator.Pick(E(), new[] { C("流浪地球2 (2023) - 备份.mkv", 80_000_000_000, "0:52/2002") }, NoneTaken);
        Assert.Equal((SourceRelocator.None, (string?)null), (status, path));

        // 候选取不到身份也不认
        Assert.Equal(SourceRelocator.None, SourceRelocator.Pick(E(), new[] { C("流浪地球2 (2023) - 原片.mkv", 80_000_000_000, null) }, NoneTaken).Status);
    }

    [Fact]
    public void LedgerWithoutFileIdentityNeverRelocates()
    {
        var e = E();
        e.SourceFileId = null;
        Assert.Equal(SourceRelocator.None, SourceRelocator.Pick(e, new[] { C("流浪地球2 (2023) - 原片.mkv", 80_000_000_000, null) }, NoneTaken).Status);
    }

    [Fact]
    public void OtherDirectoryOrSizeOrUnknownSizeIsNotFound()
    {
        Assert.Equal(SourceRelocator.None, SourceRelocator.Pick(E(), new[] { new SourceCandidate { Path = "/elsewhere/流浪地球2 (2023) - 原片.mkv", SizeBytes = 80_000_000_000, FileId = "0:52/1001" } }, NoneTaken).Status);
        Assert.Equal(SourceRelocator.None, SourceRelocator.Pick(E(), new[] { C("流浪地球2 (2023) - 原片.mkv", 79_999_999_999) }, NoneTaken).Status);
        var e = E();
        e.SourceSize = null;
        Assert.Equal(SourceRelocator.None, SourceRelocator.Pick(e, new[] { C("流浪地球2 (2023) - 原片.mkv", 80_000_000_000) }, NoneTaken).Status);
    }
}
