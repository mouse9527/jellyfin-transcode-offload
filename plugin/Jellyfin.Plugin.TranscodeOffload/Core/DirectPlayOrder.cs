using System;
using System.Collections.Generic;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

/// <summary>
/// 播放时按客户端能力挑版本（M-776 / GitHub #15）：Jellyfin 12.4 的 <c>SortMediaSources</c> 把被点的那个条目自己的版本钉在第一位
/// （<c>MediaInfoHelper.cs:367-418</c>），哪怕这台设备放不了它、同组里另一个版本能直接播放。这里只调整这一种情况：
/// <list type="bullet">
/// <item>排第一的版本能直放 → 不动；</item>
/// <item>没有一个版本能直放 → 不动（交给 Jellyfin 原来的直流 / 转码顺序）；</item>
/// <item>否则能直放的排前面，其中原片优先（画质高），再是成品；其余版本保持原来的相对顺序。</item>
/// </list>
/// 只看 Jellyfin 已经按 DeviceProfile 算好的 <c>SupportsDirectPlay</c>，不自己解析设备能力。
/// </summary>
public static class DirectPlayOrder
{
    /// <summary>需要调整时返回新顺序；不需要时返回 null（调用方保持原样）。</summary>
    public static List<T>? Reorder<T>(IReadOnlyList<T> sources, Func<T, bool> directPlay, Func<T, bool> isOutput)
    {
        ArgumentNullException.ThrowIfNull(sources);
        ArgumentNullException.ThrowIfNull(directPlay);
        ArgumentNullException.ThrowIfNull(isOutput);

        if (sources.Count < 2 || directPlay(sources[0]))
        {
            return null;
        }

        var originals = new List<T>();
        var outputs = new List<T>();
        var rest = new List<T>();
        foreach (var s in sources)
        {
            if (!directPlay(s))
            {
                rest.Add(s);
            }
            else if (isOutput(s))
            {
                outputs.Add(s);
            }
            else
            {
                originals.Add(s);
            }
        }

        if (originals.Count == 0 && outputs.Count == 0)
        {
            return null;
        }

        var result = new List<T>(sources.Count);
        result.AddRange(originals);
        result.AddRange(outputs);
        result.AddRange(rest);
        return result;
    }

    /// <summary>按成品命名规则（<see cref="TargetPlanner.IsOutputName"/>）判断一个文件是不是我们转出来的成品。</summary>
    public static bool IsOutputPath(string? path)
    {
        if (string.IsNullOrEmpty(path))
        {
            return false;
        }

        return TargetPlanner.IsOutputName(System.IO.Path.GetFileNameWithoutExtension(path));
    }
}
