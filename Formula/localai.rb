class Localai < Formula
  desc "OpenAI alternative"
  homepage "https://localai.io"
  url "https://github.com/mudler/LocalAI/releases/download/v5.1.1/LocalAI-v5.1.1-source.tar.gz"
  sha256 "72068477cb598e4ea80be42bf21af1b6c5977912d01806f02551a75ccecaae53"
  license "MIT"
  head "https://github.com/mudler/LocalAI.git", branch: "master"


  depends_on "italoag/intel/go" => :build
  depends_on "italoag/intel/node" => :build
  depends_on "italoag/intel/protobuf" => :build
  depends_on "italoag/intel/protoc-gen-go" => :build
  depends_on "italoag/intel/protoc-gen-go-grpc" => :build

  def install
    ENV["SDKROOT"] = MacOS.sdk_path if OS.mac?

    system "make", "build", "VERSION=#{version}"
    bin.install "local-ai"
  end

  test do
    addr = "127.0.0.1:#{free_port}"

    # The add-on owner opens `/` at startup, which the Linux test sandbox denies
    with_test_process(bin/"local-ai", "run", "--address", addr, "--addons-enabled=false") do
      sleep 5

      response = shell_output("curl -s -i #{addr}/readyz")
      assert_match "HTTP/1.1 200 OK", response
    end
  end

end
