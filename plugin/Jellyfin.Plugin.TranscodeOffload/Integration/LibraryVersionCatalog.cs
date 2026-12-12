using System;
using System.Collections.Generic;
using System.Linq;
using Jellyfin.Plugin.TranscodeOffload.Core;
using MediaBrowser.Controller.Dto;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>
/// 用 Jellyfin 的库实现 <see cref="IVersionCatalog"/>。
/// 不用 <c>ILibraryManager.FindByPath</c>：12.4 里它的查询没设 <c>IncludeOwnedItems</c>，会把备用版本（PrimaryVersionId 有值）
/// 和归别的条目所有的条目（OwnerId 有值，例如 Jellyfin 按文件名归组后的备用版本）滤掉，原片一旦被降为备用版本就找不到，
/// 单子永远停在 AwaitingLink、每小时触发一次扫库（M-831）。
/// </summary>
internal sealed class LibraryVersionCatalog : IVersionCatalog
{
    private readonly ILibraryManager _library;

    public LibraryVersionCatalog(ILibraryManager library)
    {
        _library = library;
    }

    /// <summary>按路径找视频条目的查询：带上备用版本和归别的条目所有的条目，不按 PresentationUniqueKey 合并。</summary>
    internal static InternalItemsQuery PathQuery(string path) => new()
    {
        Path = path,
        IsFolder = false,
        IncludeOwnedItems = true,
        IncludeAlternateVersions = true,
        GroupByPresentationUniqueKey = false,
        DtoOptions = new DtoOptions(true),
    };

    public VersionNode? FindByPath(string path, Guid? preferId)
    {
        var items = _library.GetItemList(PathQuery(path)).OfType<Video>().ToList();
        if (items.Count == 0)
        {
            return null;
        }

        var pick = preferId is Guid id ? items.FirstOrDefault(v => v.Id.Equals(id)) : null;
        pick ??= items.OrderByDescending(v => v.DateCreated).First();
        return Node(pick);
    }

    public VersionNode? FindById(Guid id)
        => _library.GetItemById(id) is Video v ? Node(v) : null;

    public IReadOnlyList<string> VersionPaths(Guid id)
        => _library.GetItemById(id) is Video v
            ? v.GetAllVersions().Select(x => x.Path).Where(p => !string.IsNullOrEmpty(p)).ToList()
            : Array.Empty<string>();

    public bool FileExists(string path) => System.IO.File.Exists(path);

    private static VersionNode Node(Video v) => new() { Id = v.Id, Path = v.Path, PrimaryVersionId = v.PrimaryVersionId };
}
