class Doxygen < Formula
  desc "Generate documentation for several programming languages"
  homepage "https://www.doxygen.nl/"
  url "https://doxygen.nl/files/doxygen-1.19.0.src.tar.gz"
  mirror "https://downloads.sourceforge.net/project/doxygen/rel-1.19.0/doxygen-1.19.0.src.tar.gz"
  sha256 "cc251f5cb22e567494d4438d4974fed676b89233bcbd1bcedc75fd5aff2a7f21"
  license "GPL-2.0-only"
  compatibility_version 1
  head "https://github.com/doxygen/doxygen.git", branch: "master"

  livecheck do
    url "https://www.doxygen.nl/download.html"
    regex(/href=.*?doxygen[._-]v?(\d+(?:\.\d+)+)[._-]src\.t/i)
  end


  depends_on "italoag/intel/bison" => :build
  depends_on "italoag/intel/cmake" => :build
  depends_on "italoag/intel/fmt"
  depends_on "italoag/intel/spdlog"

  uses_from_macos "flex" => :build, since: :big_sur
  uses_from_macos "italoag/intel/python@3.15" => :build
  uses_from_macos "italoag/intel/sqlite"

  deny_network_access!

  def install
    # Remove bundled dependencies
    rm_r(%w[
      deps/fmt
      deps/spdlog
      deps/sqlite3
    ])

    args = %W[
      -DPython_EXECUTABLE=#{which("python3")}
      -Duse_sys_fmt=ON
      -Duse_sys_spdlog=ON
      -Duse_sys_sqlite3=ON
    ]

    system "cmake", "-S", ".", "-B", "build", *args, *std_cmake_args
    system "cmake", "--build", "build"
    system "cmake", "--install", "build"
  end

  test do
    system bin/"doxygen", "-g"
    system bin/"doxygen", "Doxyfile"
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any, tahoe: "deaeefa3c873ce945014dc402cc7addbb8d62b559d06d6786ba672dc4095781f"
  end

end
