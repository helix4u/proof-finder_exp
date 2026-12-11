// Native implementations for the executable lookups made by Lean 4.35's comparator.
using System;
using System.IO;

static class PathTools {
    static int Main(string[] args) {
        if (args.Length != 1) return 2;
        if (Path.IsPathRooted(args[0])) {
            if (!File.Exists(args[0])) return 1;
            Console.WriteLine(args[0]);
            return 0;
        }
        if (args[0].IndexOfAny(new[] {'/', '\\', ':'}) >= 0) return 2;
        var name = args[0].EndsWith(".exe", StringComparison.OrdinalIgnoreCase) ? args[0] : args[0] + ".exe";
        foreach (var directory in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(';')) {
            if (!Path.IsPathRooted(directory)) continue;
            var candidate = Path.Combine(directory, name);
            if (File.Exists(candidate)) {
                Console.WriteLine(candidate);
                return 0;
            }
        }
        return 1;
    }
}
