class Serie < Formula
  desc "A rich git commit graph in your terminal, like magic"
  homepage "https://github.com/lusingander/serie"
  version "0.11.3"

  on_macos do
    if Hardware::CPU.arm?
      url "https://github.com/lusingander/serie/releases/download/v0.11.3/serie-0.11.3-aarch64-apple-darwin.tar.gz"
      sha256 "cdee3ce365fb53d9395a0dff06f33ce607a9c907e16197fe99c4f82b04143316"
    end
    if Hardware::CPU.intel?
      url "https://github.com/lusingander/serie/releases/download/v0.11.3/serie-0.11.3-x86_64-apple-darwin.tar.gz"
      sha256 "99bf4f644db6c1fa3c54959a2d07bcc06ad23f147bf28faa4bd464eb66ae4604"
    end
  end

  on_linux do
    if Hardware::CPU.intel?
      url "https://github.com/lusingander/serie/releases/download/v0.11.3/serie-0.11.3-x86_64-unknown-linux-musl.tar.gz"
      sha256 "fa2dc52e88239e4c83d28e1fecd6f76f04dcf0357395887bbba59bfbea03250e"
    end
  end

  def install
    bin.install "serie"
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "d6e5559465d0e16523767321da215eaf5b5dbcfa3e4537961787124b874f1205"
  end

end
