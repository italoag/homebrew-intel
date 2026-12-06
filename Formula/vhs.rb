class Vhs < Formula
  desc "Your CLI home video recorder"
  homepage "https://github.com/charmbracelet/vhs"
  url "https://github.com/charmbracelet/vhs/archive/refs/tags/v2.0.0.tar.gz"
  sha256 "96b1bc01eace8c6264172378be1dc3990fee555e013c5f7a1505018bc17dede5"
  license "MIT"
  head "https://github.com/charmbracelet/vhs.git", branch: "main"


  depends_on "italoag/intel/go" => :build
  depends_on "italoag/intel/ffmpeg"

  deny_network_access!

  def fetch
    system "go", "mod", "download"
  end

  def install
    system "go", "build", *std_go_args(ldflags: "-X main.Version=#{version}")

    (man1/"vhs.1").write Utils.safe_popen_read(bin/"vhs", "man")

    generate_completions_from_executable(bin/"vhs", shell_parameter_format: :cobra)
  end

  test do
    (testpath/"test.tape").write <<~TAPE
      Output test.gif
      Type "Foo Bar"
      Enter
      Sleep 1s
    TAPE

    system bin/"vhs", "validate", "test.tape"

    assert_match version.to_s, shell_output("#{bin}/vhs --version")
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "ccda405eeca235e7cc2834080b62aad25509d8a8e814f5519edb3e5e65ad6af2"
  end

end
