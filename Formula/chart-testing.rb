class ChartTesting < Formula
  desc "Testing and linting Helm charts"
  homepage "https://github.com/helm/chart-testing"
  url "https://github.com/helm/chart-testing.git",
      tag:      "v3.15.0",
      revision: "c65afcebd6649d48179fc8b30db34fa9b1459cce"
  license "Apache-2.0"
  head "https://github.com/helm/chart-testing.git", branch: "main"


  depends_on "italoag/intel/go" => :build
  depends_on "italoag/intel/helm" => :test
  depends_on "italoag/intel/yamllint" => :test
  depends_on "italoag/intel/yamale"

  conflicts_with "coreos-ct", because: "both install `ct` binaries"

  deny_network_access!

  def fetch
    system "go", "mod", "download"
  end

  def install
    # Fix default search path for configuration files, needed for ARM
    inreplace "pkg/config/config.go", "/usr/local/etc", etc
    ldflags = %W[
      -X github.com/helm/chart-testing/v#{version.major}/ct/cmd.Version=#{version}
      -X github.com/helm/chart-testing/v#{version.major}/ct/cmd.GitCommit=#{Utils.git_head}
      -X github.com/helm/chart-testing/v#{version.major}/ct/cmd.BuildDate=#{time.strftime("%F")}
    ]
    system "go", "build", *std_go_args(ldflags:, output: bin/"ct"), "./ct"
    etc.install "etc" => "ct"
    generate_completions_from_executable(bin/"ct", shell_parameter_format: :cobra)
  end

  test do
    assert_match "Lint and test", shell_output("#{bin}/ct --help")
    assert_match(/Version:\s+#{version}/, shell_output("#{bin}/ct version"))

    # Lint an empty Helm chart that we create with `helm create`
    system "helm", "create", "testchart"
    output = shell_output("#{bin}/ct lint --charts ./testchart --validate-chart-schema=false " \
                          "--validate-maintainers=false").lines.last.chomp
    assert_match "All charts linted successfully", output
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "0ad133b63b407751c9577085439adec1aca03cd775e2dbb1f9f738c558ed7677"
  end

end
