class Gonzo < Formula
  desc "Log analysis TUI"
  homepage "https://gonzo.controltheory.com/"
  url "https://github.com/control-theory/gonzo/archive/refs/tags/v0.5.1.tar.gz"
  sha256 "1a8f2a1e756ac94fc0083399a292f549da42efa68be51661354af0ce742fa120"
  license "MIT"
  head "https://github.com/control-theory/gonzo.git", branch: "main"


  depends_on "italoag/intel/go" => :build
  depends_on "italoag/intel/node" => :build

  deny_network_access!

  def fetch
    system "make", "web-deps"
    system "go", "mod", "download"
  end

  def install
    # UI build
    system "make", "web-build"

    ldflags = %W[
      -X main.version=#{version}
      -X main.commit=#{tap.user}
      -X main.buildTime=#{time.iso8601}
      -X main.goVersion=#{Formula["italoag/intel/go"].version}
    ]
    system "go", "build", *std_go_args(ldflags:), "./cmd/gonzo"

    generate_completions_from_executable(bin/"gonzo", shell_parameter_format: :cobra)
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/gonzo --version")

    (testpath/"app.log").write <<~EOS
      2025-09-01T12:00:00Z INFO app started
      2025-09-01T12:01:00Z ERROR failed to connect to db
      2025-09-01T12:02:00Z WARN retrying connection
    EOS
    output = shell_output("#{bin}/gonzo --test-mode -f #{testpath}/app.log")
    assert_match "Test completed successfully", output
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "9feb307b94e8430cba37797f3160760e2cae4a1279f3d8bed2582f8e60c61018"
  end

end
