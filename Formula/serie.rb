class Serie < Formula
  desc "A rich git commit graph in your terminal, like magic"
  homepage "https://github.com/lusingander/serie"
  version "0.11.2"

  on_macos do
    if Hardware::CPU.arm?
      url "https://github.com/lusingander/serie/releases/download/v0.11.2/serie-0.11.2-aarch64-apple-darwin.tar.gz"
      sha256 "b803797154d1fa6fa42388aee94baa3b4fce6f66d89aaad91e1555f361330232"
    end
    if Hardware::CPU.intel?
      url "https://github.com/lusingander/serie/releases/download/v0.11.2/serie-0.11.2-x86_64-apple-darwin.tar.gz"
      sha256 "6b49f72ea4b456f7f13fc6fe6a040983ae373c97f326455033e3cbf44479a6e9"
    end
  end

  on_linux do
    if Hardware::CPU.intel?
      url "https://github.com/lusingander/serie/releases/download/v0.11.2/serie-0.11.2-x86_64-unknown-linux-musl.tar.gz"
      sha256 "85dd776a6c2d1d1675ab270d6cdf1cbfd885b86c30c8f01147d9b6df62b181b1"
    end
  end

  def install
    bin.install "serie"
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "1a95bc0bf1cd3571a0e3006c77d50f6b5f23f3e725a5d156f7738c8a2f058ac3"
  end

end
