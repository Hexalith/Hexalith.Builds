// <copyright file="AttachedProfileResult.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Diagnostics;

using System.Text.Json.Serialization;

/// <summary>
/// Represents the relayed metadata-only result of one planned attached suite run against a live owner.
/// </summary>
/// <param name="Profile">The declared attached profile name.</param>
/// <param name="Status">The completed or failing attached invocation status.</param>
/// <param name="Outcome">The causal attached invocation outcome.</param>
/// <param name="Diagnostics">The metadata-only attached diagnostics.</param>
public sealed record AttachedProfileResult(
    string Profile,
    string Status,
    ToolOutcome Outcome,
    IReadOnlyList<ToolDiagnostic> Diagnostics)
{
    /// <summary>Gets the runner-issued attached run identity, when admitted.</summary>
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public string? RunId { get; init; }

    /// <summary>Gets the accepted or ended attachment record, when admitted.</summary>
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public Runtime.CompositionAttachment? Attachment { get; init; }

    /// <summary>Gets the durable v1 attached result path, when published.</summary>
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public string? TestResultPath { get; init; }
}
