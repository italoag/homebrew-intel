class Llmfit < Formula
  desc "Find what models run on your hardware"
  homepage "https://github.com/AlexsJones/llmfit"
  url "https://static.crates.io/crates/llmfit/llmfit-1.1.28.crate"
  sha256 "73a9ba19f2f6a23d272c05da8aac62beb9c38da263536c10cdf341dd93f7844e"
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
end
