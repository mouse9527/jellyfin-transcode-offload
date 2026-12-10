using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>管理员「重试」的结果。</summary>
public enum RetryResult
{
    /// <summary>已重新提交（或成品在、改为重做校验）。</summary>
    Retried,
    /// <summary>台账里没有这条，或不是失败 / 取消状态（和以前一样回 404）。</summary>
    NotFound,
    /// <summary>拿到锁后发现插件总开关关着：没提交、台账没动。</summary>
    Disabled,
}

public enum SubmitItemStatus
{
    /// <summary>已交给转码服务（交没交上看台账行的状态：drain / 连不上时是等重试）。</summary>
    Submitted,
    /// <summary>同名成品已经在磁盘上：没提交，台账记为校验中（和扫描一样）。</summary>
    OutputExists,
    /// <summary>Jellyfin 里没有这个条目。</summary>
    NotFound,
    /// <summary>拿到锁后发现插件总开关关着：没提交、台账没动。</summary>
    Disabled,
    /// <summary>台账里已经有这部片（进行中、失败、取消或已完成）：不重复提交，失败 / 取消的用「重试」。</summary>
    InLedger,
    /// <summary>按规则不转（不需要转、要人工看、文件可能还在拷贝、已有能直接播的版本…），原因在 Code / Message。</summary>
    Rejected,
}

/// <summary>「立即提交指定的一部片」的结果。</summary>
public sealed class SubmitItemResult
{
    public SubmitItemStatus Status { get; init; }

    /// <summary>机器可读的原因（Rejected / Disabled / InLedger / NotFound 时有）。</summary>
    public string? Code { get; init; }

    public string? Message { get; init; }

    /// <summary>台账行的拷贝（Submitted / OutputExists / InLedger 时有）。</summary>
    public LedgerEntry? Entry { get; init; }
}

/// <summary>扫描和「立即提交」共用的单个条目评估结论。</summary>
internal enum ItemVerdict
{
    /// <summary>不转，原因在 Code / Message。</summary>
    Skip,
    /// <summary>台账里已经有了（Entry 是那条）。</summary>
    InLedger,
    /// <summary>同名成品已在，已经以校验中写进台账（Entry 是那条）。</summary>
    OutputExists,
    /// <summary>可以提交（Entry 是还没进台账的新行）。</summary>
    Ready,
}

internal sealed class ItemEvaluation
{
    public ItemVerdict Verdict { get; init; }

    public string Code { get; init; } = string.Empty;

    public string Message { get; init; } = string.Empty;

    public LedgerEntry? Entry { get; init; }

    public static ItemEvaluation Skip(string code, string message) => new() { Verdict = ItemVerdict.Skip, Code = code, Message = message };
}
