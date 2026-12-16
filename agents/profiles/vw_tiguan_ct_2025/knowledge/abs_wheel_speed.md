# Frânare și viteză roți (ABS/ESP)

## Senzor de viteză roată – semnal lipsă
Un senzor activ de viteză (Hall/magnetorezistiv) alimentat de modulul ABS transmite un semnal pătrat proporțional cu viteza roții. Dacă o singură roată raportează ~0 km/h în mers, în timp ce celelalte trei sunt concordante, cauzele uzuale sunt: senzor defect, conector oxidat sau cablaj întrerupt, encoder magnetic (inel pe rulment sau butuc) deteriorat. Verificare: comparare viteze pe roți în date live, inspecție vizuală conector/cablaj, măsurare alimentare și semnal la senzor.

## Encoder magnetic – semnal intermitent
Un encoder murdar de particule metalice, fisurat sau montat cu întrefier incorect produce citiri care cad periodic. Simptom: viteza unei roți scade sub celelalte pe intervale scurte, în mod repetat. Verificare: inspecție encoder și rulment, joc rulment, fixare senzor, comparare formă de undă cu roata de pe aceeași axă.

## Modul ABS fără comunicație
Dacă toate mesajele unui modul dispar de pe magistrala CAN, cauzele cercetate în ordine sunt: alimentarea (siguranțe, tensiune joasă) și masa modulului, conectorul, apoi rețeaua CAN (rezistență de terminație, scurt între CAN-H/CAN-L), apoi modulul însuși. Dacă dispariția coincide cu o cădere de tensiune, tratează întâi alimentarea.
