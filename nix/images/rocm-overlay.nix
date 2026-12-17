# Build the ROCm stack for the AMD GPUs Runpod hosts only: MI300X/MI325X
# (gfx942) and MI350X/MI355X (gfx950). nixpkgs' default covers every
# generation since gfx900, which is most of the ROCm images' size.
#
# Nothing in cache.nixos.org is built this way: the ROCm libraries, magma
# and torch build from source (hours) unless a binary cache has them.

gpuTargets: final: prev: {
  rocmPackages = prev.rocmPackages.overrideScope (
    _: p: {
      clr = p.clr.override { localGpuTargets = gpuTargets; };
    }
  );

  # magma 2.9 only compiles for the GPUs in its VALID_GFXS list, which stops
  # at gfx1033 and skips gfx90a/gfx942/gfx950; without them it falls back to
  # gfx906 alone. nixpkgs' target check uses the same stale list (and throws
  # before `.override` can be reached), so call the package with a target it
  # accepts, then replace the flag.
  magma-hip =
    (final.callPackage (prev.path + "/pkgs/by-name/ma/magma/package.nix") {
      cudaSupport = false;
      rocmSupport = true;
      gpuTargets = [ "908" ];
    }).overrideAttrs
      (old: {
        postPatch = (old.postPatch or "") + ''
          substituteInPlace CMakeLists.txt --replace-fail \
            'set(VALID_GFXS "' \
            'set(VALID_GFXS "${
              final.lib.concatMapStrings (t: final.lib.removePrefix "gfx" t + ";") gpuTargets
            }'
        '';
        cmakeFlags = map (
          flag:
          if final.lib.hasPrefix "-DGPU_TARGET" flag then
            final.lib.cmakeFeature "GPU_TARGET" (final.lib.concatStringsSep "," gpuTargets)
          else
            flag
        ) old.cmakeFlags;
      });
}
