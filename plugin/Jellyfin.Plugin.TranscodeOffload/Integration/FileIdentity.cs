using System;
using System.IO;
using System.Runtime.InteropServices;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>
/// 文件身份（设备号 + inode）。同一文件系统里改名不改 inode，复制出来的、另一份同样大小的文件 inode 不同，
/// 所以能用来确认「改名后的文件就是原来那个原片」。NFS 上取的是服务器给的 fileid（Synology 上就是 inode）。
/// 只在 Linux 上可用（statx，glibc ≥ 2.28；结构体布局各架构一致），取不到返回 null——调用方此时不做自动改绑。
/// </summary>
public static class FileIdentity
{
    private const int AtFdCwd = -100;
    private const uint StatxIno = 0x100;
    private const int StatxBufferSize = 256;

    public static string? Read(string path)
    {
        if (!OperatingSystem.IsLinux() || string.IsNullOrEmpty(path))
        {
            return null;
        }

        try
        {
            var buf = new byte[StatxBufferSize];
            if (Statx(AtFdCwd, path, 0, StatxIno, buf) != 0)
            {
                return null;
            }

            var mask = BitConverter.ToUInt32(buf, 0);
            if ((mask & StatxIno) == 0)
            {
                return null;
            }

            var ino = BitConverter.ToUInt64(buf, 32);
            var devMajor = BitConverter.ToUInt32(buf, 136);
            var devMinor = BitConverter.ToUInt32(buf, 140);
            return devMajor.ToString(System.Globalization.CultureInfo.InvariantCulture) + ":"
                + devMinor.ToString(System.Globalization.CultureInfo.InvariantCulture) + "/"
                + ino.ToString(System.Globalization.CultureInfo.InvariantCulture);
        }
        catch (Exception ex) when (ex is DllNotFoundException or EntryPointNotFoundException or IOException)
        {
            return null;
        }
    }

    // struct statx：stx_mask@0，stx_ino@32，stx_dev_major@136，stx_dev_minor@140，共 256 字节（include/uapi/linux/stat.h）
    [DllImport("libc", EntryPoint = "statx", SetLastError = true, CharSet = CharSet.Ansi, BestFitMapping = false)]
    private static extern int Statx(int dirfd, string pathname, int flags, uint mask, byte[] statxbuf);
}
