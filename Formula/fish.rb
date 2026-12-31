class Fish < Formula
  desc "User-friendly command-line shell for UNIX-like operating systems"
  homepage "https://fishshell.com"
  url "https://github.com/fish-shell/fish-shell/releases/download/4.10.0/fish-4.10.0.tar.xz"
  sha256 "bb9e3147840f6160f0e45c495981ae78409e699df1f99df81f93f0b408482e98"
  license "GPL-2.0-only"
  compatibility_version 1
  head "https://github.com/fish-shell/fish-shell.git", branch: "master"

  livecheck do
    url :stable
    regex(/^v?(\d+(?:\.\d+)+)$/i)
  end


  depends_on "italoag/intel/cmake" => :build
  depends_on "italoag/intel/rust" => :build
  depends_on "italoag/intel/sphinx-doc" => :build
  depends_on "italoag/intel/pcre2"

  deny_network_access!

  def fetch
    system "cargo", "fetch", *std_cargo_fetch_args
  end

  def install
    # Fish embeds its search paths in the executable.
    relative_share = (HOMEBREW_PREFIX/"share/fish").relative_path_from(bin)
    vendor = "(path normalize $__fish_bin_dir/#{relative_share})"
    args = %W[
      -DWITH_DOCS=ON
      -Dextra_functionsdir=#{vendor}/vendor_functions.d
      -Dextra_completionsdir=#{vendor}/vendor_completions.d
      -Dextra_confdir=#{vendor}/vendor_conf.d
    ]
    system "cmake", "-S", ".", "-B", "build", *args, *std_cmake_args
    system "cmake", "--build", "build"
    (etc/"fish").mkpath
    (prefix/"etc").install_symlink etc/"fish"
    system "cmake", "--install", "build"
  end

  test do
    system bin/"fish", "-c", "echo"
    output = shell_output("#{bin}/fish -c 'set --show fish_function_path'")
    assert_match "#{HOMEBREW_PREFIX}/share/fish/vendor_functions.d", output
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any, tahoe: "3e558962f0db20d0635f3c64d0ceb598981fe8eace3fcbf96aab0c1e3698f1f9"
  end

end
