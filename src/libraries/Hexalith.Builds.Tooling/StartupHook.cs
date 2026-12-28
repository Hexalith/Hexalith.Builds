// <copyright file="StartupHook.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

using System.IO.Pipes;
using System.Reflection;
using System.Reflection.Metadata;
using System.Reflection.PortableExecutable;
using System.Security.Cryptography;

// The runtime looks for precisely this unqualified type name in DOTNET_STARTUP_HOOKS.
#pragma warning disable RCS1110, S3903
/// <summary>Records managed assembly loads inside an enrolled candidate consumer.</summary>
internal static class StartupHook
{
    /// <summary>Subscribes before the entry point executes and includes the already loaded entry assembly.</summary>
    public static void Initialize()
    {
        string? directory = Environment.GetEnvironmentVariable("HEXALITH_ARTIFACT_OBSERVATIONS");
        string? entry = Assembly.GetEntryAssembly()?.GetName().Name;
        if (directory is null || entry is null || Environment.GetEnvironmentVariable("HEXALITH_ARTIFACT_CONSUMERS")?.Split(';').Contains(entry, StringComparer.Ordinal) != true)
        {
            return;
        }

        string owner = Environment.GetEnvironmentVariable("HEXALITH_ARTIFACT_OWNER")!;
        string[] ids = Environment.GetEnvironmentVariable("HEXALITH_ARTIFACT_IDS")!.Split(';');
        if (Environment.GetEnvironmentVariable("HEXALITH_CANDIDATE_INSPECT_REPORT") == entry)
        {
            AppDomain.CurrentDomain.ProcessExit += (_, _) => Notify("report", "closing");
        }

        AppDomain.CurrentDomain.AssemblyLoad += (_, args) => Measure(args.LoadedAssembly);
        foreach (Assembly assembly in AppDomain.CurrentDomain.GetAssemblies())
        {
            Measure(assembly);
        }

        void Measure(Assembly assembly)
        {
            string? id = assembly.GetName().Name;
            if (id is null || (!ids.Contains(id, StringComparer.OrdinalIgnoreCase) && !id.Equals(owner, StringComparison.OrdinalIgnoreCase)
                && !id.StartsWith(owner + ".", StringComparison.OrdinalIgnoreCase)))
            {
                return;
            }

            // The actor SDK emits collectible proxy and dispatch code in the actor interface namespace.
            // These have no PE file. Never count them toward an inventory row or exempt a mapped DLL.
            if (owner == "Hexalith.Memories" && !ids.Contains(id, StringComparer.OrdinalIgnoreCase)
                && IsGeneratedActorCode(assembly, Assembly.GetEntryAssembly()!))
            {
                return;
            }

            string digest = "unavailable";
            if (!assembly.IsDynamic && assembly.Location.Length > 0)
            {
                using FileStream file = File.OpenRead(assembly.Location);
                using PEReader pe = new(file, PEStreamOptions.LeaveOpen);
                MetadataReader metadata = pe.GetMetadataReader();
                if (metadata.GetGuid(metadata.GetModuleDefinition().Mvid) == assembly.ManifestModule.ModuleVersionId)
                {
                    file.Position = 0;
                    digest = Convert.ToHexStringLower(SHA256.HashData(file));
                }
            }

            string name = id.All(c => char.IsAsciiLetterOrDigit(c) || c is '.' or '-' or '_') ? id : "invalid";
            Notify(name, digest);
        }

        void Notify(string name, string digest)
        {
            using NamedPipeClientStream pipe = new(".", directory, PipeDirection.InOut, PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
            pipe.Connect(5000);
            byte[] payload = new byte[1024];
            _ = System.Text.Encoding.UTF8.GetBytes(Environment.ProcessId.ToString(System.Globalization.CultureInfo.InvariantCulture) + "+" + name + "+" + entry + "+" + digest, payload);
            pipe.Write(payload);
            using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(5));
#pragma warning disable VSTHRD002 // A startup hook is synchronous. Keep the mapping alive until the runner measures it.
            pipe.ReadExactlyAsync(payload.AsMemory(0, 1), timeout.Token).AsTask().GetAwaiter().GetResult();
#pragma warning restore VSTHRD002
        }
    }

    /// <summary>Recognizes only live code generation by the actor SDK for a measured service's own actor.</summary>
    /// <param name="assembly">The newly loaded assembly.</param>
    /// <param name="entry">The service entry assembly.</param>
    /// <returns>Whether this is ephemeral SDK code rather than a candidate artifact.</returns>
    internal static bool IsGeneratedActorCode(Assembly assembly, Assembly entry)
    {
        if (!assembly.IsDynamic || !assembly.IsCollectible
            || entry.GetName().Name is not ("Hexalith.Memories.Server" or "Hexalith.Memories.AccessTelemetry")
            || assembly.GetName().Name is not { } name)
        {
            return false;
        }

        int suffix = name.LastIndexOf("_.actorV1.", StringComparison.Ordinal);
        if (suffix <= 0 || name[suffix..] is not ("_.actorV1.disp" or "_.actorV1.mt" or "_.actorV1.proxy")
            || entry.GetType(name[..suffix]) is not { IsInterface: true } actor || actor.Assembly != entry)
        {
            return false;
        }

        Type? contract = actor.GetInterface("Dapr.Actors.IActor");
        return contract?.Assembly.GetName().Name == "Dapr.Actors"
            && new System.Diagnostics.StackTrace().GetFrames().Any(frame =>
                frame.GetMethod()?.DeclaringType is { } builder && builder.Assembly == contract.Assembly
                && builder.FullName is "Dapr.Actors.Builder.CodeBuilderUtils" or "Dapr.Actors.Builder.CodeBuilderContext");
    }
}
#pragma warning restore RCS1110, S3903