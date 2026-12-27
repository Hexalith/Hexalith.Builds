// <copyright file="CandidatePolicyException.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

/// <summary>A stable, metadata-only candidate policy refusal.</summary>
/// <param name="condition">The violated policy condition.</param>
[System.Diagnostics.CodeAnalysis.SuppressMessage("Design", "CA1032:Implement standard exception constructors", Justification = "Policy refusals expose only stable named conditions and must not accept arbitrary exception text.")]
public sealed class CandidatePolicyException(string condition) : Exception("Candidate policy refused: " + condition)
{
    /// <summary>Gets the safe assembly name, when the condition identifies one artifact.</summary>
    public string? ArtifactId { get; private init; }

    /// <inheritdoc />
    public override string Message => ArtifactId is null ? base.Message : base.Message + " (" + ArtifactId + ")";

    /// <summary>Gets the stable policy condition.</summary>
    public string Condition { get; } = condition;

    /// <summary>Creates a refusal with a bounded assembly name and an unchanged condition code.</summary>
    /// <param name="id">The offending assembly name.</param>
    /// <param name="condition">The stable condition.</param>
    /// <returns>The classified refusal.</returns>
    internal static CandidatePolicyException Artifact(string? id, string condition = "artifact-identity-mismatch")
        => new(condition)
        {
            ArtifactId = id is { Length: > 0 and <= 200 } && id.All(c => char.IsAsciiLetterOrDigit(c) || c is '.' or '-' or '_') ? id : "unknown-artifact",
        };
}
