class Starship < Formula
  desc "Cross-shell prompt for astronauts"
  homepage "https://starship.rs/"
  url "https://github.com/starship/starship/archive/refs/tags/v1.28.0.tar.gz"
  sha256 "e9446b85b4cccba158637bbd2b1106d80a85b129f5f3b86605993963174271be"
  license "ISC"
  head "https://github.com/starship/starship.git", branch: "main"


  depends_on "italoag/intel/cmake" => :build
  depends_on "italoag/intel/pkgconf" => :build
  depends_on "italoag/intel/rust" => :build

  on_linux do
    depends_on "dbus"
    depends_on "zlib-ng-compat"
  end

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
    sha256 cellar: :any_skip_relocation, tahoe: "3363aeddc62e748cf78b462ca78de7b83a744837624e53b9f4d9dc3df179c2c4"
  end

end
