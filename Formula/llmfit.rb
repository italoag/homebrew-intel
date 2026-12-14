class Llmfit < Formula
  desc "Find what models run on your hardware"
  homepage "https://github.com/AlexsJones/llmfit"
  url "https://static.crates.io/crates/llmfit/llmfit-1.1.23.crate"
  sha256 "17717d1499901becb9113aa1128dd512dad870c4002dd72fc7b657b993709c67"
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
    sha256 cellar: :any_skip_relocation, tahoe: "53bd48d321215f9ddcbc8842bfb8311b04f43f17823d01dca6a9ced415060b1c"
  end

end
