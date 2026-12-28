% plot_ber.m - collect the results of the ber_demo.m sweep and plot them
% Run it on your PC after Download... (or on the server with figure saving).

files = dir(fullfile('results', 'ber_*.mat'));
EbN0 = zeros(numel(files), 1); ber = EbN0; theory = EbN0;
for k = 1:numel(files)
    r = load(fullfile(files(k).folder, files(k).name));
    EbN0(k) = r.EbN0dB; ber(k) = r.ber; theory(k) = r.theory;
end
[EbN0, i] = sort(EbN0); ber = ber(i); theory = theory(i);

f = figure('Visible', 'off');
semilogy(EbN0, ber, 'o-', EbN0, theory, '--'); grid on;
xlabel('E_b/N_0 (dB)'); ylabel('BER'); legend('simulated', 'theory');
title('BPSK over AWGN');
saveas(f, fullfile('results', 'ber_curve.png'));
fprintf('Saved results/ber_curve.png (%d points)\n', numel(EbN0));
