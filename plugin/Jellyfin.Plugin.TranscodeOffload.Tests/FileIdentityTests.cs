using Jellyfin.Plugin.TranscodeOffload.Integration;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>文件身份（statx 取设备号 + inode）：改名不变，复制会变。只在 Linux（CI）上有意义。</summary>
public sealed class FileIdentityTests : IDisposable
{
    private readonly string _dir = Path.Combine(Path.GetTempPath(), "tof-id-" + Guid.NewGuid().ToString("N"));

    public FileIdentityTests() => Directory.CreateDirectory(_dir);

    public void Dispose() => Directory.Delete(_dir, true);

    [Fact]
    public void RenameKeepsIdentityCopyChangesIt()
    {
        var a = Path.Combine(_dir, "流浪地球2 (2023).mkv");
        File.WriteAllBytes(a, new byte[4096]);
        var id = FileIdentity.Read(a);
        if (!OperatingSystem.IsLinux())
        {
            Assert.Null(id);
            return;
        }

        Assert.NotNull(id);
        var renamed = Path.Combine(_dir, "流浪地球2 (2023) - 原片.mkv");
        File.Move(a, renamed);
        Assert.Equal(id, FileIdentity.Read(renamed));

        var copy = Path.Combine(_dir, "备份.mkv");
        File.Copy(renamed, copy);
        Assert.NotEqual(id, FileIdentity.Read(copy));

        Assert.Null(FileIdentity.Read(Path.Combine(_dir, "不存在.mkv")));
    }
}
