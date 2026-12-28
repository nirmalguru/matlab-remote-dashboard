% ber_demo.m - example for MATLAB Remote Dashboard
% Bit error rate of BPSK over an AWGN channel, for one Eb/N0 value.
%
% Run it once, or as a sweep from the New job window:
%     Sweep:  EbN0dB = 0:2:10      -> six jobs, one per Eb/N0 value
% Each job saves results/ber_<EbN0dB>.mat in the script's folder.

if ~exist('EbN0dB', 'var')       % the sweep sets EbN0dB before this script runs
    EbN0dB = 4;                  % value used when you run the script on its own
end

rng('shuffle');                  % every new MATLAB starts with the same random numbers; this
                                 % gives each job its own noise
nbits = 5e6;
fprintf('Simulating %g bits at Eb/N0 = %g dB ...\n', nbits, EbN0dB);

bits  = rand(nbits, 1) > 0.5;
x     = 2 * bits - 1;                                % BPSK symbols -1 / +1
sigma = sqrt(1 / (2 * 10^(EbN0dB / 10)));            % noise std for this Eb/N0
y     = x + sigma * randn(nbits, 1);
ber   = mean((y > 0) ~= bits);
theory = 0.5 * erfc(sqrt(10^(EbN0dB / 10)));

fprintf('Eb/N0 = %5.2f dB   BER = %.3e   (theory %.3e)\n', EbN0dB, ber, theory);

if ~exist('results', 'dir'), mkdir('results'); end
save(sprintf('results/ber_%g.mat', EbN0dB), 'EbN0dB', 'ber', 'theory', 'nbits');
fprintf('Saved results/ber_%g.mat\n', EbN0dB);
