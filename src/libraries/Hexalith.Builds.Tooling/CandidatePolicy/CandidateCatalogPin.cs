// <copyright file="CandidateCatalogPin.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

/// <summary>A released assembly selected by the enrolled catalog and Platform owner lock.</summary>
/// <param name="ModuleId">Declaring module.</param>
/// <param name="Repository">Owner repository.</param>
/// <param name="CommittedRevision">Release commit.</param>
/// <param name="ContentIdentity">SHA-256 of the locked assembly member.</param>
public sealed record CandidateCatalogPin(string ModuleId, string Repository, string CommittedRevision, string ContentIdentity);
