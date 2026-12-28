// <copyright file="CandidateGateConfiguration.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

/// <summary>Independently enrolled workflow authority; never taken from request JSON.</summary>
/// <param name="WorkflowRef">The reusable Builds workflow reference at an immutable release tag.</param>
/// <param name="WorkflowSha">The enrolled exact reusable workflow commit.</param>
/// <param name="Environment">The protected approval environment.</param>
/// <param name="CallerWorkflowPath">The enrolled repository workflow path.</param>
/// <param name="CallerContentIdentity">SHA-256 of the enrolled caller workflow bytes.</param>
/// <param name="ConsumerJobId">The logical job identity executing the runner.</param>
/// <param name="ConsumerJobName">The GitHub API name of that job.</param>
public sealed record CandidateGateConfiguration(string WorkflowRef, string WorkflowSha, string Environment, string CallerWorkflowPath, string CallerContentIdentity, string ConsumerJobId, string ConsumerJobName)
{
    /// <summary>Gets the exact calling repository.</summary>
    public string? Repository { get; init; }

    /// <summary>Gets the enrolled module.</summary>
    public string? ModuleId { get; init; }

    /// <summary>Gets the required GitHub user ID.</summary>
    public long ReviewerId { get; init; }

    /// <summary>Gets the dispatch authority ID.</summary>
    public long ReleaseActorId { get; init; }

    /// <summary>Gets a value indicating whether the PR lane has been enrolled.</summary>
    public bool PullRequests { get; init; }

    /// <summary>Gets the complete artifact inventory from the protected workflow, never from the candidate.</summary>
    public IReadOnlyList<CandidateArtifact>? Artifacts { get; init; }

    /// <summary>Gets the protected profile and source, process and archive pins.</summary>
    public CandidateSuiteEnrollment? Suite { get; init; }

    /// <summary>Gets the producer's independently retained assembly hashes by exact artifact ID.</summary>
    public IReadOnlyDictionary<string, string>? ArtifactContentIdentities { get; init; }

    /// <summary>Gets the independently retained producer digest for the decision being validated.</summary>
    public string? ArtifactEvidenceIdentity { get; init; }
}