class Starship < Formula
  desc "Cross-shell prompt for astronauts"
  homepage "https://starship.rs/"
  url "https://github.com/starship/starship/archive/refs/tags/v1.28.2.tar.gz"
  sha256 "80cdadb9e462d1abe7b588fd9112cce54f5f0b0977251fabfcae71e9adf87e30"
  license "ISC"
  head "https://github.com/starship/starship.git", branch: "main"


  depends_on "italoag/intel/cmake" => :build
  depends_on "italoag/intel/pkgconf" => :build
  depends_on "italoag/intel/rust" => :build

  deny_network_access!

  def fetch
    system "cargo", "fetch", *std_cargo_fetch_args
  end

  def install
    system "cargo", "install", *std_cargo_args

    generate_completions_from_executable(bin/"starship", "completions")
  end

  test do
    ENV["STARSHIP_CONFIG"] = ""
    assert_equal "[1;32m❯[0m ", shell_output("#{bin}/starship module character")
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "08b19ad7774365be040e77555336af4c5bed1fee28c5cf0c3e24f7920aac7376"
  end

end
