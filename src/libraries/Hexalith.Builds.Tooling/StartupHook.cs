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
}
#pragma warning restore RCS1110, S3903
