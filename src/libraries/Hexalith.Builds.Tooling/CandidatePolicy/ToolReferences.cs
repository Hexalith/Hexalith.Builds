// <copyright file="ToolReferences.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

/// <summary>Immutable identifiers of the three authenticated external records.</summary>
/// <param name="Adoption">Builds adoption record digest.</param>
/// <param name="Integration">Platform reference qualification digest.</param>
/// <param name="Acceptance">Platform acceptance record digest.</param>
internal sealed record ToolReferences(string Adoption, string Integration, string Acceptance);
