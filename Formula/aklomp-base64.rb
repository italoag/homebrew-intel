class AklompBase64 < Formula
  desc "Fast Base64 stream encoder/decoder in C99, with SIMD acceleration"
  homepage "https://github.com/aklomp/akbase64"
  url "https://github.com/aklomp/akbase64/archive/refs/tags/v0.6.1.tar.gz"
  sha256 "6d1c8284d9d946e21972a56925d9283cd16d679019627c40eb7708c0b73c6550"
  license "BSD-2-Clause"
  compatibility_version 1


  depends_on "italoag/intel/cmake" => :build

  conflicts_with "base64", because: "both install `base64` binaries"

  deny_network_access!

  def install
    system "cmake", "-S", ".", "-B", "build",
                    "-DBUILD_SHARED_LIBS=ON",
                    "-DCMAKE_INSTALL_RPATH=#{rpath}",
                    *std_cmake_args
    system "cmake", "--build", "build"
    system "cmake", "--install", "build"
  end

  test do
    assert_equal "aGVsbG8=", pipe_output(bin/"base64", "hello", 0).strip
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any, tahoe: "0d0f7ddeb5a2b95322350a11ce44e507629b9e327d0d9d6a4725815fb5a526a1"
  end

end
