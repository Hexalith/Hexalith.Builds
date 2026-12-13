// <copyright file="CompositionRunResources.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Runtime;

/// <summary>
/// The live resources still tagged with one run identity.
/// </summary>
/// <param name="ContainerIds">The identities of containers labelled with the run.</param>
/// <param name="ProcessIds">The identities of processes whose environment carries the run tag.</param>
/// <param name="Unverified">A value indicating whether the resources could not be listed, so leftovers must be assumed.</param>
public sealed record CompositionRunResources(IReadOnlyList<string> ContainerIds, IReadOnlyList<int> ProcessIds, bool Unverified = false)
{
    /// <summary>
    /// Gets a value indicating whether nothing tagged with the run remains. An unverifiable listing is never empty.
    /// </summary>
    public bool IsEmpty => !Unverified && DiscoveryFailures is { Count: 0 } && ContainerIds.Count == 0 && ProcessIds.Count == 0 && WorkspaceIds.Count == 0 && ClaimIds.Count == 0;

    /// <summary>Gets owned workspaces whose deletion has not been verified.</summary>
    public IReadOnlyList<string> WorkspaceIds { get; init; } = [];

    /// <summary>Gets exclusive claims still owned by this run.</summary>
    public IReadOnlyList<string> ClaimIds { get; init; } = [];

    /// <summary>Gets metadata-only names of observations that could not be verified.</summary>
    public IReadOnlyList<string> DiscoveryFailures { get; init; } = [];

    /// <summary>Gets exact known leftover identities across every resource kind.</summary>
    [System.Diagnostics.CodeAnalysis.SuppressMessage("Major Code Smell", "S2365:Properties should not make collection or array copies", Justification = "Preserves the released public read-only projection property on this immutable record without breaking public API compatibility.")]
    public IReadOnlyList<string> ResourceIds => [.. ContainerIds.Select(id => "container:" + id), .. ProcessIds.Select(id => "process:" + id.ToString(System.Globalization.CultureInfo.InvariantCulture)), .. WorkspaceIds, .. ClaimIds];
}