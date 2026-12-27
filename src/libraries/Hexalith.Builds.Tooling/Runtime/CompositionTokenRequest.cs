// <copyright file="CompositionTokenRequest.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Runtime;

/// <summary>
/// Describes one per-run development identity token.
/// </summary>
/// <param name="Subject">The subject identity.</param>
/// <param name="Tenants">The granted tenants.</param>
/// <param name="Domains">The granted domains.</param>
/// <param name="Permissions">The granted permissions.</param>
/// <param name="GlobalAdministrator">A value indicating whether the identity is a global administrator.</param>
/// <param name="Lifetime">The token lifetime.</param>
public sealed record CompositionTokenRequest(
    string Subject,
    IReadOnlyList<string> Tenants,
    IReadOnlyList<string> Domains,
    IReadOnlyList<string> Permissions,
    bool GlobalAdministrator,
    TimeSpan Lifetime)
{
    /// <summary>Gets a value indicating whether this is a restricted Memories REST bearer.</summary>
    public bool MemoriesApi { get; init; }

    /// <summary>Gets the explicit authenticated owner surface, or null for legacy compositions without surface policy.</summary>
    public string? Surface { get; init; }

    /// <summary>Gets the optional JWT token identifier (<c>jti</c>) for run-level traceability without changing <see cref="Subject"/>.</summary>
    public string? TokenId { get; init; }
}
