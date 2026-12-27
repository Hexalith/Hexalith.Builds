// <copyright file="CatalogVersionMaterializer.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Workspace;

using System.Globalization;
using System.Runtime.ExceptionServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Xml.Linq;

using Hexalith.Builds.Tooling.Diagnostics;
using Hexalith.Builds.Tooling.Runtime;

/// <summary>Evaluates the pinned catalog away from consumer MSBuild overrides.</summary>
internal static partial class CatalogVersionMaterializer
{
    /// <summary>Writes the checked catalog snapshot beside the mapping.</summary>
    /// <param name="mapping">The resolved package mapping.</param>
    /// <param name="workspace">The run workspace.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>A task for evaluation and writing.</returns>
#pragma warning disable RCS1140 // Fail-closed parsing and process failures share WorkspaceMappingException.
    internal static async Task WriteAsync(SourceMapping mapping, string workspace, CancellationToken cancellationToken)
    {
        if (mapping.PlatformIdentity is null
            || (mapping.Mode == WorkspaceMode.Source && string.IsNullOrWhiteSpace(mapping.EffectiveCatalogCommit)))
        {
            return;
        }

        try
        {
            await WriteCoreAsync(mapping, workspace, cancellationToken).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            string path = Path.Combine(workspace, "source-mapping");
            throw Failure($"I/O failure while materializing the pinned catalog under '{path}': {exception.Message}", path);
        }
    }

#pragma warning restore RCS1140

    /// <summary>Evaluates one actual consumer name from the already materialized pinned tree.</summary>
    /// <param name="snapshotPath">The catalog snapshot beside the pinned tree.</param>
    /// <param name="projectName">The consumer's MSBuild project name.</param>
    /// <param name="pin">The pinned Builds commit.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The isolated package versions for that consumer.</returns>
    /// <exception cref="WorkspaceMappingException">The consumer name or pinned catalog cannot be evaluated.</exception>
    internal static async Task<Dictionary<string, string>> EvaluateForProjectAsync(string snapshotPath, string projectName, string pin, CancellationToken cancellationToken)
    {
        if (string.IsNullOrWhiteSpace(projectName) || projectName is "." or ".."
            || projectName.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0)
        {
            throw Failure($"Consumer project name '{projectName}' cannot be used for pinned catalog evaluation.", snapshotPath);
        }

        string root = Path.GetDirectoryName(snapshotPath) ?? throw Failure("Pinned catalog snapshot has no directory.", snapshotPath);
        string directory = Path.Combine(root, "catalog-evaluations", Guid.NewGuid().ToString("N"));
        Dictionary<string, string>? versions = null;
        Exception? failure = null;
        try
        {
            EnsureDirectory(directory);
            string catalogPath = Path.Combine(root, "pinned-tree", "Props", "Directory.Packages.props");
            versions = await EvaluateAsync(directory, catalogPath, projectName, pin, cancellationToken).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            failure = Failure($"I/O failure while evaluating the pinned catalog for '{projectName}' under '{directory}': {exception.Message}", directory);
        }
        catch (WorkspaceMappingException exception)
        {
            failure = exception;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            failure = exception;
        }

        if (!await CompositionWorkspace.TryDeleteAsync(directory, CancellationToken.None).ConfigureAwait(false))
        {
            WorkspaceMappingException cleanup = Failure($"Pinned catalog evaluation workspace '{directory}' could not be removed.", directory);
            throw failure is WorkspaceMappingException mappingFailure
                ? new WorkspaceMappingException([.. mappingFailure.Diagnostics, .. cleanup.Diagnostics])
                : cleanup;
        }

        if (failure is not null)
        {
            ExceptionDispatchInfo.Capture(failure).Throw();
        }

        return versions!;
    }

    /// <summary>Checks the materialized catalog authority before a model build or package validation.</summary>
    /// <param name="mapping">The command-resolved mapping.</param>
    /// <param name="mappingHash">The expected mapping content hash.</param>
    /// <param name="catalogFile">The retained catalog snapshot.</param>
    /// <returns>The snapshot whose complete pinned file closure matches the command.</returns>
    /// <exception cref="InvalidDataException">The pinned snapshot or file closure has changed.</exception>
    internal static CatalogVersionSnapshot ReadVerifiedSnapshot(SourceMapping mapping, string mappingHash, string catalogFile)
    {
        CatalogVersionSnapshot snapshot = ReadSnapshot(catalogFile);
        if (snapshot.Versions is null || snapshot.ProjectVersions is null || snapshot.PinnedFiles is null || snapshot.PinnedFiles.Count == 0
            || string.IsNullOrWhiteSpace(snapshot.CatalogFileHash)
            || snapshot.Versions.Any(pair => string.IsNullOrWhiteSpace(pair.Key) || string.IsNullOrWhiteSpace(pair.Value))
            || snapshot.PinnedFiles.Any(pair => string.IsNullOrWhiteSpace(pair.Key) || string.IsNullOrWhiteSpace(pair.Value))
            || snapshot.ProjectVersions.Any(project => string.IsNullOrWhiteSpace(project.Key)
                || project.Value?.Any(pair => string.IsNullOrWhiteSpace(pair.Key) || string.IsNullOrWhiteSpace(pair.Value)) != false))
        {
            throw new InvalidDataException("Pinned catalog snapshot is missing required versions or file hash.");
        }

        string pinnedRoot = Path.Combine(Path.GetDirectoryName(catalogFile) ?? string.Empty, "pinned-tree");
        string pinnedFile = Path.Combine(pinnedRoot, "Props", "Directory.Packages.props");
        string actualFileHash = Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(pinnedFile)));
        return !snapshot.PinnedFiles.TryGetValue("Props/Directory.Packages.props", out string? recordedCatalogHash) || !string.Equals(recordedCatalogHash, snapshot.CatalogFileHash, StringComparison.OrdinalIgnoreCase) || !string.Equals(actualFileHash, snapshot.CatalogFileHash, StringComparison.OrdinalIgnoreCase) || snapshot.PinnedFiles.Any(pair => !PinnedFileMatches(pinnedRoot, pair)) || Directory.EnumerateFiles(pinnedRoot, "*", SearchOption.AllDirectories).Any(path => !snapshot.PinnedFiles.ContainsKey(Path.GetRelativePath(pinnedRoot, path).Replace('\\', '/'))) || !string.Equals(snapshot.Hash, CatalogVersionSnapshot.ComputeHash(snapshot.MappingHash, snapshot.CatalogCommit, snapshot.CatalogFileHash, snapshot.PinnedFiles, snapshot.Versions, snapshot.ProjectVersions), StringComparison.OrdinalIgnoreCase) || !string.Equals(snapshot.MappingHash, mappingHash, StringComparison.OrdinalIgnoreCase) || !string.Equals(snapshot.CatalogCommit, mapping.EffectiveCatalogCommit, StringComparison.OrdinalIgnoreCase) ? throw new InvalidDataException("Pinned catalog snapshot differs from the command-resolved identity.") : snapshot;
    }

    /// <summary>Checks one materialized file against its recorded pinned hash.</summary>
    /// <param name="pinnedRoot">The materialized tree root.</param>
    /// <param name="file">The relative file and expected hash.</param>
    /// <returns>Whether the normalized path is lexically inside the tree and the file has the recorded bytes.</returns>
    internal static bool PinnedFileMatches(string pinnedRoot, KeyValuePair<string, string> file)
    {
        if (Path.IsPathRooted(file.Key) || file.Key.Contains('\\', StringComparison.Ordinal))
        {
            return false;
        }

        string root = Path.GetFullPath(pinnedRoot) + Path.DirectorySeparatorChar;
        string path = Path.GetFullPath(Path.Combine(pinnedRoot, file.Key));
        StringComparison comparison = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
        return path.StartsWith(root, comparison) && File.Exists(path)
            && string.Equals(Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(path))), file.Value, StringComparison.OrdinalIgnoreCase);
    }

    /// <summary>Reads the retained catalog snapshot.</summary>
    /// <param name="path">The snapshot path.</param>
    /// <returns>The deserialized catalog snapshot.</returns>
    /// <exception cref="InvalidDataException">The snapshot is empty.</exception>
    internal static CatalogVersionSnapshot ReadSnapshot(string path)
    {
        using FileStream stream = new(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
        return JsonSerializer.Deserialize<CatalogVersionSnapshot>(stream)
            ?? throw new InvalidDataException("Pinned catalog snapshot is empty.");
    }

    private static async Task WriteCoreAsync(SourceMapping mapping, string workspace, CancellationToken cancellationToken)
    {
        string pin = mapping.EffectiveCatalogCommit
            ?? throw Failure("Platform identity has no Builds catalog pin.", mapping.Root);
        string builds = mapping.EffectiveBuildsRoot;
        string directory = Path.Combine(workspace, "source-mapping");
        EnsureDirectory(directory);
        string treeDirectory = Path.Combine(directory, "pinned-tree");
        Dictionary<string, string> pinnedFiles = [with(StringComparer.Ordinal)];
        _ = await MaterializeFileAsync(builds, pin, treeDirectory, "Props/Directory.Packages.props", pinnedFiles, cancellationToken).ConfigureAwait(false);
        string catalogPath = Path.Combine(treeDirectory, "Props", "Directory.Packages.props");
        IReadOnlyList<string> projectNames = ConditionalProjectNames(pinnedFiles.Keys.Select(path => (
            Path: Path.Combine(treeDirectory, path),
            Text: ReadPinnedText(Path.Combine(treeDirectory, path)))));
        const string defaultProject = "__HXW_DefaultCatalog__";
        Dictionary<string, IReadOnlyDictionary<string, string>> projectVersions = await EvaluateCatalogViewsAsync(
            directory, catalogPath, [defaultProject, .. projectNames], pin, cancellationToken).ConfigureAwait(false);
        foreach (string project in projectVersions.Keys.ToArray())
        {
            Dictionary<string, string> view = projectVersions[project].ToDictionary(StringComparer.OrdinalIgnoreCase);
            CandidatePolicy.MemoriesCandidate.Project(mapping.Candidate, view);
            projectVersions[project] = view;
        }

        IReadOnlyDictionary<string, string> versions = projectVersions[defaultProject];
        _ = projectVersions.Remove(defaultProject);

        string catalogFileHash = pinnedFiles["Props/Directory.Packages.props"];
        CatalogVersionSnapshot snapshot = new(
            mapping.ContentHash,
            pin,
            catalogFileHash,
            pinnedFiles,
            versions,
            projectVersions,
            CatalogVersionSnapshot.ComputeHash(mapping.ContentHash, pin, catalogFileHash, pinnedFiles, versions, projectVersions));
        await WritePinnedBytesAsync(Path.Combine(directory, "catalog-versions.json"), JsonSerializer.SerializeToUtf8Bytes(snapshot), cancellationToken).ConfigureAwait(false);
    }

    private static async Task<string> MaterializeFileAsync(
        string builds,
        string pin,
        string treeDirectory,
        string relativePath,
        Dictionary<string, string> pinnedFiles,
        CancellationToken cancellationToken,
        bool optional = false)
    {
        string fullPath = Path.GetFullPath(Path.Combine(treeDirectory, relativePath));
        string treeRoot = Path.GetFullPath(treeDirectory) + Path.DirectorySeparatorChar;
        if (!fullPath.StartsWith(treeRoot, StringComparison.Ordinal) || relativePath.Contains(':', StringComparison.Ordinal))
        {
            throw Failure($"Pinned catalog import '{relativePath}' escapes the pinned Builds tree.", treeDirectory);
        }

        string gitPath = Path.GetRelativePath(treeDirectory, fullPath).Replace('\\', '/');
        if (pinnedFiles.ContainsKey(gitPath))
        {
            return ReadPinnedText(fullPath);
        }

        if (optional)
        {
            CompositionProcessResult entry = await GitWorkspaceProcess.RunAsync(builds, cancellationToken, "ls-tree", "-z", pin, "--", gitPath).ConfigureAwait(false);
            if (!entry.Started || entry.TimedOut || entry.OutputTruncated || entry.ExitCode != 0)
            {
                throw Failure($"Pinned Builds import '{gitPath}' cannot be inspected at {pin}.", builds);
            }

            if (entry.Output.Length == 0)
            {
                return string.Empty;
            }

            if (!PlatformIdentityResolver.IsRegularBlob(entry.Output, gitPath))
            {
                throw Failure($"Pinned Builds import '{gitPath}' is not a regular blob at {pin}.", builds);
            }
        }

        CompositionProcessResult result = await GitWorkspaceProcess.RunAsync(builds, cancellationToken, "show", pin + ":" + gitPath).ConfigureAwait(false);
        if (!result.Started || result.TimedOut || result.OutputTruncated || result.ExitCode != 0)
        {
            throw Failure($"Pinned Builds file '{gitPath}' at {pin} cannot be read from '{builds}'.", builds);
        }

        string contents = result.Output;
        pinnedFiles.Add(gitPath, Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(contents))));
        EnsureDirectory(Path.GetDirectoryName(fullPath)!);
        await WritePinnedTextAsync(fullPath, contents, cancellationToken).ConfigureAwait(false);
        try
        {
            XDocument document = XDocument.Parse(contents);
            foreach (XElement element in document.Descendants().Where(element => element.Name.LocalName == "Import"))
            {
                string? imports = element.Attribute("Project")?.Value;
                if (string.IsNullOrWhiteSpace(imports))
                {
                    throw Failure($"Pinned Builds import in '{gitPath}' has no project path.", fullPath);
                }

                foreach (string import in imports.Split(';', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
                {
                    string path = import.Replace("$(MSBuildThisFileDirectory)", string.Empty, StringComparison.OrdinalIgnoreCase);
                    if (path.Contains("$(", StringComparison.Ordinal) || path.Contains('*', StringComparison.Ordinal))
                    {
                        throw Failure($"Pinned catalog import '{import}' cannot be resolved solely from the pinned tree.", fullPath);
                    }

                    string child = Path.GetRelativePath(treeDirectory, Path.GetFullPath(Path.Combine(Path.GetDirectoryName(fullPath)!, path)));
                    bool conditional = !string.IsNullOrWhiteSpace(element.Attribute("Condition")?.Value)
                        || element.Ancestors().Any(parent => parent.Name.LocalName == "ImportGroup"
                            && !string.IsNullOrWhiteSpace(parent.Attribute("Condition")?.Value));
                    _ = await MaterializeFileAsync(builds, pin, treeDirectory, child, pinnedFiles, cancellationToken, conditional).ConfigureAwait(false);
                }
            }
        }
        catch (System.Xml.XmlException exception)
        {
            throw Failure($"Pinned Builds file '{gitPath}' is invalid XML: {exception.Message}", fullPath);
        }

        return contents;
    }

    private static IReadOnlyList<string> ConditionalProjectNames(IEnumerable<(string Path, string Text)> files)
    {
        HashSet<string> names = [with(StringComparer.Ordinal)];
        foreach ((string path, string catalog) in files)
        {
            try
            {
                XDocument document = XDocument.Parse(catalog);
                foreach (XElement item in document.Root!.Elements("ItemGroup").Elements("HexalithCatalogConsumer"))
                {
                    string name = (string?)item.Attribute("Include") ?? string.Empty;
                    if (!ConsumerName().IsMatch(name) || name is "." or ".." || name.Equals("__HXW_DefaultCatalog__", StringComparison.OrdinalIgnoreCase))
                    {
                        throw new InvalidDataException($"Invalid catalog consumer identity '{name}'.");
                    }

                    _ = names.Add(name);
                }

                foreach (string condition in document.Root.DescendantsAndSelf().Attributes("Condition")
                    .Select(attribute => attribute.Value)
                    .Where(value => value.Contains("MSBuildProjectName", StringComparison.OrdinalIgnoreCase)))
                {
                    MatchCollection matches = ProjectNameCondition().Matches(condition);
                    if (matches.Count == 0)
                    {
                        // The actual consumer is evaluated on demand by the build task.
                        continue;
                    }

                    foreach (string name in matches.Select(match => match.Groups["name"].Value))
                    {
                        if (name.Equals("__HXW_DefaultCatalog__", StringComparison.OrdinalIgnoreCase))
                        {
                            throw new InvalidDataException($"Reserved MSBuildProjectName in condition '{condition}'.");
                        }

                        _ = names.Add(name);
                    }
                }
            }
            catch (Exception exception) when (exception is System.Xml.XmlException or InvalidDataException)
            {
                throw Failure($"Pinned catalog has an invalid project-name condition: {exception.Message}", path);
            }
        }

        return [.. names.Order(StringComparer.Ordinal)];
    }

    private static async Task<Dictionary<string, IReadOnlyDictionary<string, string>>> EvaluateCatalogViewsAsync(
        string directory, string catalogPath, IReadOnlyList<string> names, string pin, CancellationToken cancellationToken)
    {
        // Run a trusted driver in a separate SDK process. The task evaluates each pinned
        // project without executing targets from any imported catalog.
        string batch = Path.Combine(directory, "catalog-evaluations", Guid.NewGuid().ToString("N"));
        EnsureDirectory(batch);
        try
        {
            XElement projects = new("ItemGroup");
            Dictionary<string, string> wrappers = [with(StringComparer.Ordinal)];
            foreach (string name in names)
            {
                // Preserve the MSBuild project name on case-insensitive filesystems.
                string projectDirectory = Path.Combine(batch, wrappers.Count.ToString(CultureInfo.InvariantCulture));
                EnsureDirectory(projectDirectory);
                string wrapper = Path.Combine(projectDirectory, name + ".proj");
                await WritePinnedTextAsync(wrapper, new XElement("Project", new XElement("Import", new XAttribute("Project", catalogPath))).ToString(), cancellationToken).ConfigureAwait(false);
                wrappers.Add(name, wrapper);
                projects.Add(new XElement("CatalogProject", new XAttribute("Include", wrapper)));
            }

            string driver = Path.Combine(batch, "evaluate.targets");

            // The SDK process loads the task and supplies its MSBuild dependencies.
            Type taskAssemblyOwner = typeof(CatalogVersionMaterializer);
            string taskName = taskAssemblyOwner.Namespace + "." + nameof(CatalogEvaluationTask);
            XElement root = new(
                "Project",
                projects,
                new XElement("UsingTask", new XAttribute("TaskName", taskName), new XAttribute("AssemblyFile", taskAssemblyOwner.Assembly.Location)),
                new XElement("Target", new XAttribute("Name", "Evaluate"), new XElement(nameof(CatalogEvaluationTask), new XAttribute("Projects", "@(CatalogProject)"))));
            await WritePinnedTextAsync(driver, root.ToString(), cancellationToken).ConfigureAwait(false);
            CompositionProcessResult result = await CompositionProcess.RunAsync(
                CompositionProcess.CreateStartInfo("dotnet", ["msbuild", driver, "-t:Evaluate", "-nologo", "-noAutoResponse", "-nr:false"], directory, null),
                TimeSpan.FromMinutes(2),
                1_048_576,
                cancellationToken).ConfigureAwait(false);
            if (!result.Started || result.TimedOut || result.OutputTruncated || result.ExitCode != 0)
            {
                throw Failure($"Pinned Builds catalog {pin} could not be evaluated: {result.ErrorOutput} {result.Output}", catalogPath);
            }

            Dictionary<string, IReadOnlyDictionary<string, string>> views = [with(StringComparer.Ordinal)];
            foreach ((string name, string wrapper) in wrappers)
            {
                string path = wrapper + ".json";
                if (new FileInfo(path).Length > 1_048_576)
                {
                    throw Failure($"Evaluated catalog for '{name}' exceeds the size limit.", catalogPath);
                }

                string json = await File.ReadAllTextAsync(path, cancellationToken).ConfigureAwait(false);
                Dictionary<string, string> values = JsonSerializer.Deserialize<Dictionary<string, string>>(json)
                    ?? throw Failure($"Missing evaluated catalog for '{name}'.", catalogPath);
                views.Add(name, new Dictionary<string, string>(values, StringComparer.OrdinalIgnoreCase));
            }

            return views;
        }
        finally
        {
            Directory.Delete(batch, recursive: true);
        }
    }

    private static async Task<Dictionary<string, string>> EvaluateAsync(
        string directory,
        string catalogPath,
        string projectName,
        string pin,
        CancellationToken cancellationToken)
    {
        string wrapperPath = Path.Combine(directory, projectName + ".proj");
        await WritePinnedTextAsync(wrapperPath, "<Project><Import Project=\"" + XmlEscape(catalogPath) + "\" /></Project>", cancellationToken).ConfigureAwait(false);
        CompositionProcessResult evaluated = await CompositionProcess.RunAsync(
            CompositionProcess.CreateStartInfo("dotnet", ["msbuild", wrapperPath, "-nologo", "-noAutoResponse", "-getItem:PackageVersion"], directory, new Dictionary<string, string>(StringComparer.Ordinal)
            {
                ["DOTNET_CLI_USE_MSBUILD_SERVER"] = "false",
                ["MSBUILDUSESERVER"] = "0",
            }),
            TimeSpan.FromMinutes(2),
            1_048_576,
            cancellationToken).ConfigureAwait(false);
        if (!evaluated.Started || evaluated.TimedOut || evaluated.OutputTruncated || evaluated.ExitCode != 0)
        {
            string detail = (evaluated.ErrorOutput + " " + evaluated.Output).Trim();
            throw Failure($"Pinned Builds catalog {pin} could not be evaluated in isolation for project '{projectName}': {detail[..Math.Min(detail.Length, 500)]}.", catalogPath);
        }

        try
        {
            using JsonDocument result = JsonDocument.Parse(evaluated.Output);
            JsonElement packages = result.RootElement.GetProperty("Items").GetProperty("PackageVersion");
            Dictionary<string, string> versions = [with(StringComparer.OrdinalIgnoreCase)];
            foreach (JsonElement package in packages.EnumerateArray())
            {
                string name = package.GetProperty("Identity").GetString() ?? throw new JsonException("Empty package ID.");
                string version = package.GetProperty("Version").GetString() ?? throw new JsonException("Empty catalog version.");
                if (string.IsNullOrWhiteSpace(name) || string.IsNullOrWhiteSpace(version))
                {
                    throw new JsonException($"Empty package ID or catalog version for '{name}'.");
                }

                if (!versions.TryAdd(name, version))
                {
                    throw new JsonException($"Duplicate catalog package '{name}'.");
                }
            }

            return versions;
        }
        catch (Exception exception) when (exception is JsonException or KeyNotFoundException or InvalidOperationException)
        {
            throw Failure($"Pinned Builds catalog {pin} has an invalid evaluation result for project '{projectName}': {exception.Message}", catalogPath);
        }
    }

    private static void EnsureDirectory(string path)
    {
        try
        {
            _ = Directory.CreateDirectory(path);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            throw Failure($"I/O failure creating pinned catalog directory '{path}': {exception.Message}", path);
        }
    }

    private static string ReadPinnedText(string path)
    {
        try
        {
            return File.ReadAllText(path);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            throw Failure($"I/O failure reading pinned catalog file '{path}': {exception.Message}", path);
        }
    }

    private static async Task WritePinnedTextAsync(string path, string contents, CancellationToken cancellationToken)
    {
        try
        {
            await File.WriteAllTextAsync(path, contents, cancellationToken).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            throw Failure($"I/O failure writing pinned catalog file '{path}': {exception.Message}", path);
        }
    }

    private static async Task WritePinnedBytesAsync(string path, byte[] contents, CancellationToken cancellationToken)
    {
        try
        {
            await File.WriteAllBytesAsync(path, contents, cancellationToken).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            throw Failure($"I/O failure writing pinned catalog snapshot '{path}': {exception.Message}", path);
        }
    }

    [GeneratedRegex(@"\A[A-Za-z0-9_][A-Za-z0-9_.-]*\z", RegexOptions.CultureInvariant, 1000)]
    private static partial Regex ConsumerName();

    [GeneratedRegex("[\\\"']\\$\\(MSBuildProjectName\\)[\\\"']\\s*(?:==|!=)\\s*[\\\"'](?<name>[A-Za-z0-9_.-]+)[\\\"']|[\\\"'](?<name>[A-Za-z0-9_.-]+)[\\\"']\\s*(?:==|!=)\\s*[\\\"']\\$\\(MSBuildProjectName\\)[\\\"']|\\$\\(MSBuildProjectName\\.Equals\\('(?<name>[A-Za-z0-9_.-]+)'\\)\\)", RegexOptions.CultureInvariant | RegexOptions.IgnoreCase, 1000)]
    private static partial Regex ProjectNameCondition();

    private static string XmlEscape(string value) => System.Security.SecurityElement.Escape(value) ?? string.Empty;

    private static WorkspaceMappingException Failure(string message, string path) => new(new ToolDiagnostic(
        "HXW009", ToolPhase.Prerequisite, ToolFailureCategory.PrerequisiteUnavailable, message, path));
}