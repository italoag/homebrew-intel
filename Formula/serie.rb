class Serie < Formula
  desc "A rich git commit graph in your terminal, like magic"
  homepage "https://github.com/lusingander/serie"
  version "0.11.1"

  on_macos do
    if Hardware::CPU.arm?
      url "https://github.com/lusingander/serie/releases/download/v0.11.1/serie-0.11.1-aarch64-apple-darwin.tar.gz"
      sha256 "594aa04ab65a8f8e61c3f4f30147197274a2b78b1fd606706f56a96ea53c9790"
    end
    if Hardware::CPU.intel?
      url "https://github.com/lusingander/serie/releases/download/v0.11.1/serie-0.11.1-x86_64-apple-darwin.tar.gz"
      sha256 "a57f14a3f41e3c1d462b7f28915f949d59755ab02b01e34656f2c76aeae69446"
    end
  end

  on_linux do
    if Hardware::CPU.intel?
      url "https://github.com/lusingander/serie/releases/download/v0.11.1/serie-0.11.1-x86_64-unknown-linux-musl.tar.gz"
      sha256 "0b25d6727a2a43f6782a26262ed64f77c86356c3ad805c339451b570def55c86"
    end
  end

  def install
    bin.install "serie"
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "bc0ac74b3343b9186de04fc8abdceed70900b382226a0680675274daaec07804"
  end

end
