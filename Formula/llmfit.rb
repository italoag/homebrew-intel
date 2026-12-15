class Llmfit < Formula
  desc "Find what models run on your hardware"
  homepage "https://github.com/AlexsJones/llmfit"
  url "https://static.crates.io/crates/llmfit/llmfit-1.1.24.crate"
  sha256 "877494d1b165090b1cfc19cfb4cc02008761fb7fe6d00297d550ea9d7439f62a"
  license "MIT"
  head "https://github.com/AlexsJones/llmfit.git", branch: "main"


  depends_on "italoag/intel/rust" => :build

  allow_network_access! :test

  def fetch
    system "cargo", "fetch", "--locked"
  end

  def install
    system "cargo", "install", *std_cargo_args
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/llmfit --version")
    assert_match(/Found \d+ model\(s\)/i, shell_output("#{bin}/llmfit search llama"))
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "60935e5dfbe6fb4334106bad4d5d0c9fed4fc97b00d7983825a7ddb52899630b"
  end

end
