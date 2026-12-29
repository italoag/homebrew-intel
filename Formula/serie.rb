class Serie < Formula
  desc "A rich git commit graph in your terminal, like magic"
  homepage "https://github.com/lusingander/serie"
  version "0.11.4"

  on_macos do
    if Hardware::CPU.arm?
      url "https://github.com/lusingander/serie/releases/download/v0.11.4/serie-0.11.4-aarch64-apple-darwin.tar.gz"
      sha256 "d34477581960cafe439d877465b17d906a54840fce3934efd0df847c6cda2467"
    end
    if Hardware::CPU.intel?
      url "https://github.com/lusingander/serie/releases/download/v0.11.4/serie-0.11.4-x86_64-apple-darwin.tar.gz"
      sha256 "b8e17f5e08025334eaaea4b2e49b2a80cb281e9978dcac684e4e850f2daa1930"
    end
  end

  on_linux do
    if Hardware::CPU.intel?
      url "https://github.com/lusingander/serie/releases/download/v0.11.4/serie-0.11.4-x86_64-unknown-linux-musl.tar.gz"
      sha256 "6612ced3a089e78d252a125fbef0b21c852ec6f0ca0b7dea2adfe2771f183170"
    end
  end

  def install
    bin.install "serie"
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "c77e6ad3cc0f0f3af8f1d43f54fa9ebd0db69463332b160837b6550fe3ef43ef"
  end

end
